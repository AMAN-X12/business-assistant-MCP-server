"""Agent tests: the real tool-calling loop against the REAL MCP server, with a scripted LLM stand-in.

The scripted LLM only decides WHICH tools to call. Everything else is real: the discovered MCP
tools, the MCP client, the server, SQLite. Final answers are built from the tool results the
agent hands back, which proves the results really travel back to the model.
"""

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from agent import (
    MAX_CALLS_PER_ROUND, AgentConnectionError, AgentError, InventoryAgent, LLMError, Message, ToolCall,
    build_system_prompt, normalize_arguments,
)
from mcp_client import MCPClient, ServerConnectionError

ROOT = Path(__file__).resolve().parent.parent
FAKES = Path(__file__).parent / "fake_servers"


class ScriptedLLM:
    """Each step is a function(messages) -> Message. Records every request it receives."""

    model_name = "scripted-llm"

    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests: list[dict] = []

    async def generate(self, system_prompt, messages, tools):
        self.requests.append({"system": system_prompt, "messages": list(messages), "tools": [t.name for t in tools]})
        step = self.steps.pop(0)
        return step(messages)


def call(*calls):
    """Step: the model asks for tools."""
    return lambda messages: Message(role="model", tool_calls=[ToolCall(n, a, f"id{i}") for i, (n, a) in enumerate(calls)])


def say(text):
    return lambda messages: Message(role="model", text=text)


def last_tool_results(messages):
    """The tool results (dicts) most recently sent back to the model."""
    return [o.content for o in next(m for m in reversed(messages) if m.role == "tool").outcomes]


@pytest.fixture
async def mcp(db_path):
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        yield client


# ---------- the complete cycle ----------
async def test_full_cycle_tool_result_reaches_the_model(mcp):
    def answer(messages):
        (result,) = last_tool_results(messages)
        names = [p["product_name"] for p in result["result"]["products"]]
        return Message(role="model", text=f"{result['result']['count']} low-stock products, e.g. {names[0]}")

    llm = ScriptedLLM(call(("get_low_stock_products", {})), answer)
    agent = InventoryAgent(mcp, llm)
    result = await agent.ask("Which products have low stock?")

    assert result.text == "9 low-stock products, e.g. Google Pixel 8"      # built from REAL database data
    assert [t.name for t in result.tool_traces] == ["get_low_stock_products"] and result.rounds == 2
    assert result.complete
    # request 1: question + all 5 discovered tools; request 2: also contains the tool call and its result
    assert llm.requests[0]["tools"] == [t.name for t in mcp.tools] and len(llm.requests[0]["tools"]) == 5
    assert [m.role for m in llm.requests[1]["messages"]] == ["user", "model", "tool"]


async def test_multiple_rounds_and_multiple_calls_per_round(mcp):
    def second(messages):
        products = last_tool_results(messages)[0]["result"]["products"]
        return Message(role="model", tool_calls=[ToolCall("check_stock", {"product_id": p["product_id"]}, f"s{p['product_id']}")
                                                 for p in products[:2]])

    def final(messages):
        results = last_tool_results(messages)
        return Message(role="model", text=" / ".join(f"{r['result']['product_name']}={r['result']['stock_quantity']}" for r in results))

    llm = ScriptedLLM(call(("search_products", {"query": "laptops"})), second, final)
    result = await InventoryAgent(mcp, llm).ask("laptop stock?")
    assert [t.name for t in result.tool_traces] == ["search_products", "check_stock", "check_stock"]
    assert result.rounds == 3 and "=" in result.text
    # the second tool message carried two outcomes, matching the two calls
    assert len(llm.requests[2]["messages"][-1].outcomes) == 2


async def test_parallel_calls_in_one_round(mcp):
    llm = ScriptedLLM(call(("get_low_stock_products", {}), ("get_sales_summary", {})),
                      lambda m: Message(role="model", text=f"{len(last_tool_results(m))} results"))
    result = await InventoryAgent(mcp, llm).ask("low stock and sales overview")
    assert result.text == "2 results" and len(result.tool_traces) == 2


async def test_question_without_tools_is_flagged_as_not_from_database(mcp):
    llm = ScriptedLLM(say("Hello! Ask me about stock or sales."))
    result = await InventoryAgent(mcp, llm).ask("hi")
    assert result.text.startswith("Hello") and result.tool_traces == []


# ---------- errors are passed back to the model, which can react ----------
async def test_tool_error_is_returned_to_the_model(mcp):
    def final(messages):
        (result,) = last_tool_results(messages)
        assert "error" in result and "No product found" in result["error"]
        return Message(role="model", text="That product does not exist.")

    llm = ScriptedLLM(call(("get_product_details", {"product_id": 9999})), final)
    result = await InventoryAgent(mcp, llm).ask("details of 9999")
    assert result.text == "That product does not exist." and result.tool_traces[0].is_error


async def test_model_can_correct_its_own_bad_call(mcp):
    seen = []

    def retry(messages):
        seen.append(last_tool_results(messages)[0])
        return Message(role="model", tool_calls=[ToolCall("check_stock", {"product_id": 7}, "b")])

    llm = ScriptedLLM(call(("check_stock", {"product_name": "logitech"})), retry,
                      lambda m: Message(role="model", text=str(last_tool_results(m)[0]["result"]["stock_quantity"])))
    result = await InventoryAgent(mcp, llm).ask("stock of logitech")
    assert "product_id" in seen[0]["error"]            # server told the model how to fix the call
    assert result.text == "0"


@pytest.mark.parametrize("bad_call, fragment", [
    (("no_such_tool", {}), "no tool named"),
    (("get_product_details", {"product_id": "two"}), "should be integer"),
    (("get_product_details", {}), "missing required"),
])
async def test_invalid_model_calls_become_error_results_not_crashes(mcp, bad_call, fragment):
    captured = []
    llm = ScriptedLLM(call(bad_call), lambda m: (captured.append(last_tool_results(m)[0]), Message(role="model", text="ok"))[1])
    result = await InventoryAgent(mcp, llm).ask("x")
    assert fragment in captured[0]["error"] and result.tool_traces[0].is_error


async def test_float_ids_and_nulls_from_the_model_are_normalized(mcp):
    llm = ScriptedLLM(call(("get_product_details", {"product_id": 2.0}), ("search_products", {"query": "mouse", "category": None, "limit": 3.0})),
                      lambda m: Message(role="model", text=json.dumps([r["result"].get("product_name", r["result"].get("count")) for r in last_tool_results(m)])))
    result = await InventoryAgent(mcp, llm).ask("x")
    assert not any(t.is_error for t in result.tool_traces)
    assert json.loads(result.text) == ["Lenovo ThinkPad E14", 2]


def test_normalize_arguments_unit():
    from mcp.types import Tool
    tool = Tool(name="t", inputSchema={"type": "object", "properties": {
        "a": {"type": "integer"}, "b": {"anyOf": [{"type": "integer"}, {"type": "null"}]}, "c": {"type": "number"}}})
    assert normalize_arguments(tool, {"a": 3.0, "b": None, "c": 2.0}) == {"a": 3, "b": None, "c": 2.0}
    assert normalize_arguments(tool, {"a": None}) == {}
    assert normalize_arguments(tool, {"a": 2.5}) == {"a": 2.5}   # not integral: left for the validator to reject


async def test_too_many_calls_in_one_round_are_answered_not_dropped(mcp):
    n = MAX_CALLS_PER_ROUND + 2
    llm = ScriptedLLM(call(*[("check_stock", {"product_id": 1})] * n), lambda m: Message(role="model", text="done"))
    await InventoryAgent(mcp, llm).ask("x")
    outcomes = llm.requests[1]["messages"][-1].outcomes
    assert len(outcomes) == n                                  # every call got a response
    assert [o.is_error for o in outcomes] == [False] * MAX_CALLS_PER_ROUND + [True] * 2


async def test_round_limit_stops_endless_tool_loops(mcp):
    llm = ScriptedLLM(*[call(("get_low_stock_products", {}))] * 3)
    agent = InventoryAgent(mcp, llm, max_tool_rounds=3)
    result = await agent.ask("loop forever")
    assert not result.complete and "could not finish" in result.text and len(llm.requests) == 3
    assert agent._turns == []                                  # a failed attempt is not remembered


# ---------- input, history, LLM failures ----------
@pytest.mark.parametrize("bad", ["", "   ", None, "x" * 2001])
async def test_bad_questions_are_rejected_without_calling_the_llm(mcp, bad):
    llm = ScriptedLLM()
    with pytest.raises(AgentError):
        await InventoryAgent(mcp, llm).ask(bad)
    assert llm.requests == []


async def test_follow_up_questions_see_earlier_turns_and_clear_resets(mcp):
    llm = ScriptedLLM(say("first"), say("second"), say("third"))
    agent = InventoryAgent(mcp, llm)
    await agent.ask("one")
    await agent.ask("two")
    assert [m.text for m in llm.requests[1]["messages"] if m.role == "user"] == ["one", "two"]
    agent.clear_history()
    await agent.ask("three")
    assert [m.text for m in llm.requests[2]["messages"]] == ["three"]


async def test_history_window_is_limited(mcp):
    llm = ScriptedLLM(*[say("a")] * 5)
    agent = InventoryAgent(mcp, llm, max_history_turns=2)
    for i in range(5):
        await agent.ask(f"q{i}")
    assert [m.text for m in llm.requests[4]["messages"] if m.role == "user"] == ["q2", "q3", "q4"]


async def test_llm_failure_propagates_and_is_not_remembered(mcp):
    def boom(messages):
        raise LLMError("Gemini rate limit")

    agent = InventoryAgent(mcp, ScriptedLLM(boom))
    with pytest.raises(LLMError, match="rate limit"):
        await agent.ask("x")
    assert agent._turns == []


def test_system_prompt_forbids_fabrication_and_contains_todays_date():
    prompt = build_system_prompt(date(2026, 12, 19))
    assert "2026-12-19" in prompt and "Saturday" in prompt
    for phrase in ("Never state or estimate", "call the appropriate tool", "say so plainly", "not available",
                   "`truncated` is true, the list is only partial"):
        assert phrase in prompt


async def test_event_log_shows_the_lifecycle(mcp):
    lines = []
    llm = ScriptedLLM(call(("check_stock", {"product_id": 7})), say("done"))
    await InventoryAgent(mcp, llm, on_event=lines.append).ask("stock of 7")
    text = "\n".join(lines)
    for expected in ("question:", "round 1: asking scripted-llm", "model requested 1 tool call(s): check_stock",
                     "-> check_stock", "<- ok", "round 2: final answer"):
        assert expected in text


# ---------- MCP connection problems ----------
def echo_client():
    return MCPClient(args=[str(FAKES / "echo_server.py")])


async def test_agent_reconnects_after_the_connection_dropped():
    async with echo_client() as mcp:
        with pytest.raises(ServerConnectionError):
            await mcp.call_tool("die")                      # kill the server under the agent's feet
        assert not mcp.is_connected
        llm = ScriptedLLM(call(("echo", {"text": "hi"})), lambda m: Message(role="model", text=last_tool_results(m)[0]["result"]["echoed"]))
        result = await InventoryAgent(mcp, llm).ask("say hi")
        assert result.text == "hi" and mcp.is_connected


async def test_connection_lost_during_a_tool_call_is_retried_once_then_reported():
    async with echo_client() as mcp:
        llm = ScriptedLLM(call(("die", {})))                # this tool kills the server every time
        with pytest.raises(AgentConnectionError, match="Lost connection"):
            await InventoryAgent(mcp, llm).ask("crash it")


async def test_llm_is_never_called_without_tools():
    async with echo_client() as mcp:
        with pytest.raises(ServerConnectionError):
            await mcp.call_tool("die")
        mcp.args = ["/no/such/server.py"]                   # reconnecting is impossible now
        llm = ScriptedLLM(say("I will just guess!"))
        with pytest.raises(AgentConnectionError, match="Cannot reach"):
            await InventoryAgent(mcp, llm).ask("how many laptops?")
        assert llm.requests == []                           # the LLM was never given the chance to invent an answer


# ---------- command line ----------
def run_agent_cli(*args, **env):
    full_env = {**os.environ, "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", **env}
    return subprocess.run([sys.executable, "agent.py", *args], cwd=ROOT, env=full_env, capture_output=True, text=True, timeout=60)


def test_cli_without_api_key_fails_cleanly():
    r = run_agent_cli("hello")
    assert r.returncode == 1 and "GEMINI_API_KEY is not set" in r.stderr and "Traceback" not in r.stderr


def test_cli_placeholder_key_is_rejected():
    r = run_agent_cli("hello", GEMINI_API_KEY="your-key-here")
    assert r.returncode == 1 and "GEMINI_API_KEY is not set" in r.stderr


def test_api_key_is_not_hardcoded_anywhere():
    for path in list(ROOT.glob("*.py")) + list((ROOT / "inventory_mcp").rglob("*.py")) + list((ROOT / "scripts").glob("*.py")):
        text = path.read_text()
        assert "AIza" not in text, f"possible API key in {path}"
