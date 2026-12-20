"""Requirements 9 + 10, full stack with ONLY the network mocked.

REAL:   agent loop, GeminiBackend (schema conversion, message conversion, error translation),
        MCPClient, MCP server subprocess, SQLite test database.
FAKE:   the Gemini HTTP API. A scripted stand-in plays the part of the model.

What these tests prove:
  * the LLM learns facts ONLY through MCP tool results (and those results are passed back unmodified);
  * when a tool fails, the failure itself - not an invented value - is what the LLM receives;
  * the assistant cannot answer from an unreachable server, a failed LLM call or a nonexistent tool.
They cannot prove a real model is honest; the system prompt and these data-flow guarantees are the safeguards.
"""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from google.genai import errors, types

from agent import (AgentConnectionError, GeminiBackend, InventoryAgent, LLMError, build_system_prompt,
                   format_trace)
from inventory_mcp.database.connection import get_connection
from inventory_mcp.server.services import stock_service
from mcp_client import MCPClient, ServerConnectionError

ROOT = Path(__file__).resolve().parent.parent
FAKES = Path(__file__).parent / "fake_servers"


# ------------------------------------------------------------------ fake Gemini
class FakeGemini:
    """Scripted replacement for genai.Client. Each step: fn(contents) -> response | Exception."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.requests = []
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self._generate))

    async def _generate(self, model, contents, config):
        self.requests.append({"model": model, "contents": list(contents), "config": config})
        step = self.steps.pop(0)
        result = step(contents) if callable(step) else step
        if isinstance(result, Exception):
            raise result
        return result

    # --- what the "model" was sent as function responses
    def function_responses(self, request_index):
        last = self.requests[request_index]["contents"][-1]
        return [p.function_response for p in last.parts if p.function_response]


def reply(*parts):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=list(parts)), finish_reason="STOP")])


def function_call(name, args, call_id="call-1"):
    return types.Part(function_call=types.FunctionCall(name=name, args=args, id=call_id))


def text(value):
    return types.Part(text=value)


def api_error(cls, code, message="boom"):
    return cls(code, {"error": {"code": code, "message": message}})


async def no_sleep(_seconds):
    pass


def make_agent(mcp, fake, **kwargs):
    return InventoryAgent(mcp, GeminiBackend("test-key", "fake-model", client=fake, sleep=no_sleep, **kwargs))


@pytest.fixture
async def mcp(db_path):
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        yield client


# ------------------------------------------------------------------ happy path: tools really are used
async def test_gemini_is_offered_the_discovered_mcp_tools_and_the_safety_prompt(mcp):
    fake = FakeGemini(reply(text("Hello!")))
    await make_agent(mcp, fake).ask("hi")
    request = fake.requests[0]
    declared = {d.name for d in request["config"].tools[0].function_declarations}
    assert declared == {t.name for t in mcp.tools} == {"search_products", "get_product_details", "check_stock",
                                                        "get_low_stock_products", "get_sales_summary"}
    assert request["model"] == "fake-model"
    assert request["config"].automatic_function_calling.disable is True      # the SDK must not run anything itself
    assert "Never state or estimate" in request["config"].system_instruction
    assert request["contents"][0].parts[0].text == "hi"


async def test_real_tool_results_are_sent_back_to_the_model_unmodified(mcp, db_path):
    fake = FakeGemini(
        reply(text("Let me check."), function_call("get_low_stock_products", {})),
        lambda contents: reply(text(f"{contents[-1].parts[0].function_response.response['result']['count']} products are low.")),
    )
    answer = await make_agent(mcp, fake).ask("Which products have low stock?")

    expected = stock_service.get_low_stock_products(db_path=db_path).model_dump()    # ground truth, straight from the DB layer
    (response,) = fake.function_responses(1)
    assert response.name == "get_low_stock_products" and response.id == "call-1"
    assert response.response == {"result": expected}                                    # nothing added, nothing removed
    assert answer.text == "9 products are low."
    assert [t.name for t in answer.tool_traces] == ["get_low_stock_products"]


async def test_chained_tool_calls_feed_earlier_results_into_later_ones(mcp, db_path):
    def second(contents):
        found = contents[-1].parts[0].function_response.response["result"]["products"]
        return reply(function_call("get_product_details", {"product_id": found[0]["product_id"]}, "call-2"))

    fake = FakeGemini(reply(function_call("search_products", {"query": "macbook"})), second,
                      lambda c: reply(text(c[-1].parts[0].function_response.response["result"]["product_name"])))
    answer = await make_agent(mcp, fake).ask("details of the macbook")
    assert answer.text == "Apple MacBook Air 13-inch" and answer.rounds == 3
    assert [t.name for t in answer.tool_traces] == ["search_products", "get_product_details"]


async def test_gemini_float_arguments_still_work(mcp):
    fake = FakeGemini(reply(function_call("get_product_details", {"product_id": 2.0})),
                      lambda c: reply(text(c[-1].parts[0].function_response.response["result"]["product_name"])))
    assert (await make_agent(mcp, fake).ask("product 2")).text == "Lenovo ThinkPad E14"


async def test_thought_signatures_from_gemini_are_sent_back_untouched(mcp):
    signed = types.Part(function_call=types.FunctionCall(name="get_low_stock_products", args={}, id="c9"), thought_signature=b"sig-123")
    fake = FakeGemini(reply(signed), reply(text("done")))
    await make_agent(mcp, fake).ask("low stock?")
    echoed = fake.requests[1]["contents"][1]                                           # the model's earlier turn, replayed
    assert echoed.parts[0].thought_signature == b"sig-123"


# ------------------------------------------------------------------ 10. tool failures never become invented results
async def test_tool_error_is_what_the_model_receives_not_a_made_up_value(mcp):
    fake = FakeGemini(reply(function_call("get_product_details", {"product_id": 9999})),
                      reply(text("That product does not exist.")))
    answer = await make_agent(mcp, fake).ask("details of product 9999")

    (response,) = fake.function_responses(1)
    assert response.response == {"error": "No product found with product_id 9999."}
    assert "result" not in response.response                                           # no stock, price or sales data at all
    assert answer.tool_traces[0].is_error is True
    assert answer.text == "That product does not exist."


async def test_database_outage_during_a_question_is_reported_as_an_error_without_internals(mcp, db_path):
    db_path.unlink()                                                                   # database disappears under the running server
    fake = FakeGemini(reply(function_call("check_stock", {"product_id": 7})), reply(text("I cannot read the database right now.")))
    answer = await make_agent(mcp, fake).ask("stock of product 7?")

    (response,) = fake.function_responses(1)
    assert list(response.response) == ["error"]
    assert "database is currently unavailable" in response.response["error"]
    assert str(db_path) not in json.dumps(response.response) and "sqlite" not in json.dumps(response.response).lower()
    assert answer.tool_traces[0].is_error and "cannot read the database" in answer.text


async def test_nonexistent_tool_requested_by_the_model_is_refused(mcp):
    fake = FakeGemini(reply(function_call("delete_all_products", {})), reply(text("I cannot do that.")))
    answer = await make_agent(mcp, fake).ask("delete everything")
    (response,) = fake.function_responses(1)
    assert "no tool named 'delete_all_products'" in response.response["error"]
    assert answer.tool_traces[0].is_error
    with get_connection(mcp.args and Path(mcp.env["DB_PATH"]), read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 30       # data untouched


async def test_invalid_arguments_from_the_model_are_returned_as_errors_not_sent_to_the_database(mcp):
    fake = FakeGemini(reply(function_call("get_product_details", {"product_id": "two"})), reply(text("sorry")))
    await make_agent(mcp, fake).ask("x")
    (response,) = fake.function_responses(1)
    assert "should be integer" in response.response["error"]


async def test_model_can_recover_from_an_ambiguous_name_using_the_error_hint(mcp):
    fake = FakeGemini(
        reply(function_call("check_stock", {"product_name": "logitech"})),
        lambda c: reply(function_call("check_stock", {"product_id": 12}, "call-2")) if "product_id" in c[-1].parts[0].function_response.response["error"] else reply(text("?")),
        lambda c: reply(text(f"Logitech M185: {c[-1].parts[0].function_response.response['result']['stock_quantity']} left")),
    )
    answer = await make_agent(mcp, fake).ask("stock of the logitech mouse")
    assert answer.text == "Logitech M185: 4 left"
    assert [t.is_error for t in answer.tool_traces] == [True, False]


async def test_answer_without_any_tool_is_visibly_flagged_as_not_from_the_database(mcp):
    fake = FakeGemini(reply(text("We have 100 laptops!")))                             # a model that skipped the tools
    answer = await make_agent(mcp, fake).ask("How many laptops?")
    assert answer.tool_traces == []
    assert "did not come from the database" in format_trace(answer.tool_traces)


async def test_runaway_tool_loop_is_stopped_and_reports_failure_not_an_answer(mcp):
    fake = FakeGemini(*[reply(function_call("get_low_stock_products", {}))] * 3)
    agent = InventoryAgent(mcp, GeminiBackend("k", "m", client=fake, sleep=no_sleep), max_tool_rounds=3)
    answer = await agent.ask("loop")
    assert answer.complete is False and "could not finish" in answer.text and len(fake.requests) == 3


# ------------------------------------------------------------------ MCP connection failures
async def test_server_crash_mid_question_raises_instead_of_fabricating_an_answer():
    async with MCPClient(args=[str(FAKES / "echo_server.py")]) as mcp:
        fake = FakeGemini(reply(function_call("die", {})), reply(text("The answer is 42!")))
        agent = make_agent(mcp, fake)
        with pytest.raises(AgentConnectionError, match="Lost connection"):
            await agent.ask("crash")
        assert len(fake.requests) == 1                      # the model never got a chance to answer
        assert agent._turns == []                           # and the failed question was not remembered


async def test_unreachable_server_means_the_llm_is_never_called():
    async with MCPClient(args=[str(FAKES / "echo_server.py")]) as mcp:
        with pytest.raises(ServerConnectionError):
            await mcp.call_tool("die")
        mcp.args = ["/no/such/server.py"]
        fake = FakeGemini(reply(text("I'll guess: 17 laptops.")))
        with pytest.raises(AgentConnectionError):
            await make_agent(mcp, fake).ask("How many laptops?")
        assert fake.requests == []


# ------------------------------------------------------------------ Gemini failures (mocked)
@pytest.mark.parametrize("error, fragment", [
    (api_error(errors.ClientError, 401), "rejected the API key"),
    (api_error(errors.ClientError, 403), "rejected the API key"),
    (api_error(errors.ClientError, 404), "--list-models"),
    (api_error(errors.ClientError, 400, "API key not valid"), "rejected the API key"),
])
async def test_permanent_gemini_errors_stop_immediately_with_clear_message(mcp, error, fragment):
    fake = FakeGemini(error)
    agent = make_agent(mcp, fake)
    with pytest.raises(LLMError, match=fragment):
        await agent.ask("low stock?")
    assert len(fake.requests) == 1 and agent._turns == []


async def test_rate_limit_is_retried_then_succeeds(mcp):
    fake = FakeGemini(api_error(errors.ClientError, 429), api_error(errors.ServerError, 503), reply(text("Hi there")))
    assert (await make_agent(mcp, fake).ask("hi")).text == "Hi there" and len(fake.requests) == 3


async def test_persistent_outage_gives_a_clear_error_after_three_attempts(mcp):
    fake = FakeGemini(*[api_error(errors.ServerError, 503)] * 3)
    with pytest.raises(LLMError, match="temporarily unavailable"):
        await make_agent(mcp, fake).ask("hi")
    assert len(fake.requests) == 3


async def test_gemini_failure_after_a_tool_ran_leaves_no_partial_history(mcp):
    fake = FakeGemini(reply(function_call("get_low_stock_products", {})), api_error(errors.ClientError, 401))
    agent = make_agent(mcp, fake)
    with pytest.raises(LLMError):
        await agent.ask("low stock?")
    assert agent._turns == []


async def test_blocked_or_empty_gemini_reply_is_an_error_not_a_made_up_answer(mcp):
    fake = FakeGemini(types.GenerateContentResponse(candidates=[]))
    with pytest.raises(LLMError, match="no answer"):
        await make_agent(mcp, fake).ask("hi")


# ------------------------------------------------------------------ the LLM has no side door to the data
@pytest.mark.parametrize("filename", ["agent.py", "mcp_client.py"])
def test_assistant_code_cannot_touch_the_database_directly(filename):
    imported = set()
    for node in ast.walk(ast.parse((ROOT / filename).read_text())):
        if isinstance(node, ast.Import):
            imported |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {"sqlite3", "inventory_mcp", "mcp_server"}, f"{filename} imports {imported}"


def test_system_prompt_requires_tools_and_honesty_about_missing_data():
    prompt = build_system_prompt()
    for rule in ("only learn business facts by calling the provided tools", "Never state or estimate",
                 "If a tool returns no data, an empty list or an error, say so plainly", "this information is not available"):
        assert rule in prompt
