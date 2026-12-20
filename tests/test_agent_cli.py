"""The command-line chat (agent.py): interactive loop, single-question mode, --list-models and error paths.

The LLM is a scripted stand-in; the MCP server and database are real (isolated test database).
"""

import argparse
from types import SimpleNamespace

import pytest
from google.genai import errors

import agent
from agent import AgentError, InventoryAgent, LLMError, Message
from mcp_client import MCPClient
from tests.test_agent import ScriptedLLM, call, say, last_tool_results


@pytest.fixture
async def mcp(db_path):
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        yield client


def feed_input(monkeypatch, *lines):
    """Make input() return the given lines, then raise EOFError (like Ctrl-D)."""
    it = iter(lines)

    def fake_input(prompt=""):
        try:
            return next(it)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr("builtins.input", fake_input)


def stock_answer(messages):
    (result,) = last_tool_results(messages)
    return Message(role="model", text=f"Pixel stock: {result['result']['stock_quantity']}")


# ---------- one answer ----------
async def test_answer_once_prints_the_answer_and_which_tools_were_used(mcp, capsys):
    ia = InventoryAgent(mcp, ScriptedLLM(call(("check_stock", {"product_id": 7})), stock_answer))
    assert await agent.answer_once(ia, "stock of 7?") is True
    out = capsys.readouterr().out
    assert "Assistant> Pixel stock: 0" in out and "[tools used: check_stock]" in out


async def test_answer_once_shows_tool_errors_in_the_footer(mcp, capsys):
    ia = InventoryAgent(mcp, ScriptedLLM(call(("get_product_details", {"product_id": 9999})), say("No such product.")))
    await agent.answer_once(ia, "details 9999")
    assert "[tools used: get_product_details (error)]" in capsys.readouterr().out


async def test_answer_once_warns_when_no_tool_was_used(mcp, capsys):
    await agent.answer_once(InventoryAgent(mcp, ScriptedLLM(say("Hello!"))), "hi")
    assert "did not come from the database" in capsys.readouterr().out


@pytest.mark.parametrize("failure", [LLMError("Gemini rate limit or quota reached."), AgentError("Please type a question.")])
async def test_answer_once_reports_failures_politely_without_traceback(mcp, capsys, failure):
    def boom(messages):
        raise failure

    assert await agent.answer_once(InventoryAgent(mcp, ScriptedLLM(boom)), "anything") is False
    out = capsys.readouterr().out
    assert out.startswith("Assistant> Sorry - ") and str(failure) in out and "Traceback" not in out


async def test_unexpected_exception_does_not_end_the_chat_session(mcp, monkeypatch, capsys):
    def programming_error(messages):
        raise KeyError("bug inside the backend")

    feed_input(monkeypatch, "first question", "second question", "/exit")
    await agent.chat_loop(InventoryAgent(mcp, ScriptedLLM(programming_error, say("Still here."))), {"on": False})
    out = capsys.readouterr().out
    assert "unexpected error occurred (KeyError" in out        # reported to the user, honestly
    assert "Still here." in out                                # and the session carried on
    assert "Traceback" not in out


async def test_answer_once_returns_false_on_unexpected_exception(mcp, capsys):
    def programming_error(messages):
        raise ValueError("boom")

    assert await agent.answer_once(InventoryAgent(mcp, ScriptedLLM(programming_error)), "x") is False


# ---------- the interactive loop ----------
async def test_chat_loop_handles_commands_questions_and_exit(mcp, monkeypatch, capsys):
    llm = ScriptedLLM(call(("check_stock", {"product_id": 7})), stock_answer)
    feed_input(monkeypatch, "", "/help", "/tools", "/verbose", "stock of product 7", "/clear", "/exit", "never reached")
    ia = InventoryAgent(mcp, llm)
    state = {"on": False}
    await agent.chat_loop(ia, state)
    out = capsys.readouterr().out
    assert "Commands:" in out
    for tool in mcp.tools:
        assert tool.name in out                               # /tools lists what was discovered
    assert "Step logs ON" in out and state["on"] is True
    assert "Pixel stock: 0" in out and "Conversation cleared." in out
    assert ia._turns == []                                    # /clear forgot the conversation
    assert len(llm.requests) == 2                             # the blank line and commands never reached the LLM


async def test_chat_loop_ends_on_eof_and_ctrl_c(mcp, monkeypatch, capsys):
    feed_input(monkeypatch)                                   # immediate EOF
    await agent.chat_loop(InventoryAgent(mcp, ScriptedLLM()), {"on": False})

    def interrupt(prompt=""):
        raise KeyboardInterrupt
    monkeypatch.setattr("builtins.input", interrupt)
    await agent.chat_loop(InventoryAgent(mcp, ScriptedLLM()), {"on": False})   # returns instead of crashing


async def test_chat_loop_survives_an_llm_error_and_keeps_going(mcp, monkeypatch, capsys):
    def boom(messages):
        raise LLMError("Gemini is down")

    feed_input(monkeypatch, "first question", "second question", "/exit")
    await agent.chat_loop(InventoryAgent(mcp, ScriptedLLM(boom, say("Back again."))), {"on": False})
    out = capsys.readouterr().out
    assert "Sorry - Gemini is down" in out and "Back again." in out


# ---------- run(): the whole CLI wiring (Gemini replaced, MCP real) ----------
def args(**overrides):
    base = {"question": [], "verbose": False, "model": None, "list_models": False}
    return argparse.Namespace(**{**base, **overrides})


def patch_gemini(monkeypatch, llm):
    created = {}
    monkeypatch.setattr(agent, "get_api_key", lambda: "test-key")

    def factory(api_key, model, **kwargs):
        created.update(api_key=api_key, model=model, **kwargs)
        llm.model_name = model
        return llm

    monkeypatch.setattr(agent, "GeminiBackend", factory)
    return created


async def test_run_single_question_mode(monkeypatch, capsys):
    created = patch_gemini(monkeypatch, ScriptedLLM(call(("check_stock", {"product_id": 7})), stock_answer))
    code = await agent.run(args(question=["stock", "of", "7?"]))
    captured = capsys.readouterr()
    assert code == 0 and "Pixel stock: 0" in captured.out and "[tools used: check_stock]" in captured.out
    assert created["api_key"] == "test-key" and created["model"] == agent.get_model()
    assert "Connected to MCP server 'inventory-assistant' with 5 tools" in captured.err
    assert "[agent]" not in captured.err and "[mcp  ]" not in captured.err   # quiet unless --verbose


async def test_run_verbose_shows_the_lifecycle_and_model_override(monkeypatch, capsys):
    created = patch_gemini(monkeypatch, ScriptedLLM(call(("check_stock", {"product_id": 7})), stock_answer))
    await agent.run(args(question=["stock of 7?"], verbose=True, model="my-model"))
    err = capsys.readouterr().err
    assert created["model"] == "my-model"
    for step in ("[agent] question:", "round 1: asking my-model", "[mcp  ] -> check_stock", "[mcp  ] <- ok", "round 2: final answer"):
        assert step in err


async def test_run_returns_failure_code_when_the_question_fails(monkeypatch, capsys):
    def boom(messages):
        raise LLMError("quota")

    patch_gemini(monkeypatch, ScriptedLLM(boom))
    assert await agent.run(args(question=["hi"])) == 1


async def test_run_interactive_mode(monkeypatch, capsys):
    patch_gemini(monkeypatch, ScriptedLLM(say("Hello from the assistant.")))
    feed_input(monkeypatch, "hi", "/exit")
    assert await agent.run(args()) == 0
    assert "Hello from the assistant." in capsys.readouterr().out


# ---------- main(): configuration and error handling ----------
def test_main_without_api_key_returns_1_with_clear_message(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GOOGLE_API_KEY", "")
    assert agent.main(["hello"]) == 1
    assert "GEMINI_API_KEY is not set" in capsys.readouterr().err


def test_main_list_models_prints_only_models_that_can_generate_text(monkeypatch, capsys):
    models = [SimpleNamespace(name="models/zeta-model", supported_actions=["generateContent"]),
              SimpleNamespace(name="models/alpha-model", supported_actions=["generateContent", "countTokens"]),
              SimpleNamespace(name="models/embedder", supported_actions=["embedContent"]),
              SimpleNamespace(name="models/no-actions", supported_actions=None)]
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(agent.genai, "Client", lambda api_key: SimpleNamespace(models=SimpleNamespace(list=lambda: models)))
    assert agent.main(["--list-models"]) == 0
    assert capsys.readouterr().out.split() == ["alpha-model", "zeta-model"]


def test_main_reports_gemini_api_errors_without_traceback(monkeypatch, capsys):
    def failing_client(api_key):
        def list_models():
            raise errors.ClientError(403, {"error": {"code": 403, "message": "API key invalid"}})
        return SimpleNamespace(models=SimpleNamespace(list=list_models))

    monkeypatch.setenv("GEMINI_API_KEY", "bad")
    monkeypatch.setattr(agent.genai, "Client", failing_client)
    assert agent.main(["--list-models"]) == 1
    err = capsys.readouterr().err
    assert "Gemini API error (403)" in err and "Traceback" not in err


def test_main_reports_mcp_problems_without_traceback(monkeypatch, capsys):
    from mcp_client import ServerConnectionError

    async def failing_run(_args):
        raise ServerConnectionError("server script not found")

    monkeypatch.setattr(agent, "run", failing_run)
    assert agent.main(["hi"]) == 1
    assert "could not use the MCP server: server script not found" in capsys.readouterr().err


@pytest.mark.parametrize("value, expected", [("", None), ("0.2", 0.2), ("1", 1.0)])
def test_temperature_setting(monkeypatch, value, expected):
    monkeypatch.setenv("GEMINI_TEMPERATURE", value)
    assert agent.get_temperature() == expected


def test_invalid_temperature_is_a_clear_config_error(monkeypatch):
    monkeypatch.setenv("GEMINI_TEMPERATURE", "warm")
    with pytest.raises(agent.AgentConfigError, match="must be a number"):
        agent.get_temperature()
