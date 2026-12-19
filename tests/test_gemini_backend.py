"""GeminiBackend tests WITHOUT network: schema conversion, message conversion, parsing, retries, errors."""

from types import SimpleNamespace

import pytest
from google.genai import errors, types

from agent import (
    AgentConfigError, GeminiBackend, LLMError, Message, ToolCall, ToolOutcome, build_function_declarations,
    get_api_key, to_gemini_schema,
)
from mcp_client import MCPClient


# ---------- fakes ----------
class FakeModels:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    async def generate_content(self, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def fake_client(*results):
    models = FakeModels(*results)
    return SimpleNamespace(aio=SimpleNamespace(models=models)), models


def response(*parts, finish="STOP"):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=list(parts)) if parts else None,
        finish_reason=finish)])


def backend(*results, **kwargs):
    client, models = fake_client(*results)
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    return GeminiBackend("key", "test-model", client=client, sleep=fake_sleep, **kwargs), models, sleeps


def api_error(cls, code, message="boom", status="X"):
    return cls(code, {"error": {"code": code, "message": message, "status": status}})


USER = [Message(role="user", text="hi")]


# ---------- schema conversion ----------
async def test_all_discovered_tools_convert_to_valid_gemini_declarations(db_path):
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        declarations = build_function_declarations(client.tools)
        by_name = {d.name: d for d in declarations}
    assert set(by_name) == {"search_products", "get_product_details", "check_stock", "get_low_stock_products", "get_sales_summary"}
    assert by_name["get_low_stock_products"].parameters is None            # no-argument tool: no `parameters`
    search = by_name["search_products"].parameters
    assert search.required == ["query"]
    assert search.properties["limit"].minimum == 1 and search.properties["limit"].maximum == 50
    assert "default: 10" in search.properties["limit"].description
    assert search.properties["category"].nullable is True
    assert by_name["get_product_details"].description


def test_schema_conversion_removes_unsupported_keywords():
    converted = to_gemini_schema({
        "type": "object", "title": "X", "properties": {
            "a": {"anyOf": [{"type": "integer", "minimum": 1}, {"type": "null"}], "default": None, "title": "A", "description": "d"},
            "b": {"type": "string", "default": "x"}, "c": {"$ref": "#/$defs/E"}},
        "required": ["b", "ghost"], "$defs": {"E": {"type": "string", "enum": ["p", "q"]}}})
    assert converted["required"] == ["b"]                                   # unknown names dropped
    assert converted["properties"]["a"] == {"type": "integer", "minimum": 1, "nullable": True, "description": "d"}
    assert converted["properties"]["b"]["description"] == "(default: x)"
    assert converted["properties"]["c"] == {"type": "string", "enum": ["p", "q"]}
    assert "title" not in str(converted) and "anyOf" not in str(converted) and "$ref" not in str(converted)


# ---------- message conversion ----------
def test_messages_convert_to_gemini_contents_with_function_call_ids():
    tool_call = ToolCall("check_stock", {"product_id": 7}, id="abc")
    messages = [
        Message(role="user", text="stock of 7?"),
        Message(role="model", tool_calls=[tool_call]),
        Message(role="tool", outcomes=[ToolOutcome(tool_call, {"result": {"stock_quantity": 0}})]),
    ]
    contents = GeminiBackend.to_contents(messages)
    assert [c.role for c in contents] == ["user", "model", "user"]
    assert contents[1].parts[0].function_call.name == "check_stock" and contents[1].parts[0].function_call.id == "abc"
    fr = contents[2].parts[0].function_response
    assert fr.name == "check_stock" and fr.id == "abc" and fr.response == {"result": {"stock_quantity": 0}}


def test_raw_model_content_is_kept_so_thought_signatures_survive():
    raw = types.Content(role="model", parts=[types.Part(text="x", thought_signature=b"sig")])
    contents = GeminiBackend.to_contents([Message(role="model", text="x", raw=raw)])
    assert contents[0] is raw


# ---------- generate ----------
async def test_generate_sends_tools_and_disables_automatic_function_calling(db_path):
    b, models, _ = backend(response(types.Part(text="hello")))
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        reply = await b.generate("SYSTEM", USER, client.tools)
    cfg = models.calls[0]["config"]
    assert reply.text == "hello" and reply.tool_calls == []
    assert models.calls[0]["model"] == "test-model"
    assert cfg.system_instruction == "SYSTEM"
    assert cfg.automatic_function_calling.disable is True                    # WE run the tools, via MCP
    assert len(cfg.tools[0].function_declarations) == 5


async def test_generate_parses_function_calls_and_ignores_thought_summaries():
    fc = types.Part(function_call=types.FunctionCall(name="check_stock", args={"product_id": 7}, id="c1"))
    b, _, _ = backend(response(types.Part(text="thinking...", thought=True), types.Part(text="Checking."), fc))
    reply = await b.generate("S", USER, [])
    assert reply.text == "Checking."
    assert reply.tool_calls == [ToolCall("check_stock", {"product_id": 7}, "c1")]
    assert reply.raw.parts[2].function_call.name == "check_stock"


# ---------- errors & retries ----------
async def test_transient_server_errors_are_retried_with_backoff():
    b, models, sleeps = backend(api_error(errors.ServerError, 503), api_error(errors.ServerError, 503),
                                response(types.Part(text="finally")))
    assert (await b.generate("S", USER, [])).text == "finally"
    assert len(models.calls) == 3 and sleeps == [2, 4]


async def test_rate_limit_gives_up_after_max_attempts_with_clear_message():
    b, models, sleeps = backend(*[api_error(errors.ClientError, 429, status="RESOURCE_EXHAUSTED")] * 3)
    with pytest.raises(LLMError, match="rate limit or quota"):
        await b.generate("S", USER, [])
    assert len(models.calls) == 3 and sleeps == [2, 4]


@pytest.mark.parametrize("code, message, fragment", [
    (401, "bad", "rejected the API key"),
    (403, "denied", "rejected the API key"),
    (400, "API key not valid. Please pass a valid API key.", "rejected the API key"),
    (404, "model gone", "--list-models"),
    (400, "Invalid argument: foo", "rejected the request (400)"),
])
async def test_permanent_errors_are_not_retried(code, message, fragment):
    b, models, sleeps = backend(api_error(errors.ClientError, code, message))
    with pytest.raises(LLMError, match=fragment.replace("(", r"\(").replace(")", r"\)")):
        await b.generate("S", USER, [])
    assert len(models.calls) == 1 and sleeps == []


async def test_network_failures_are_retried_then_reported():
    import httpx
    b, models, _ = backend(*[httpx.ConnectError("no route")] * 3)
    with pytest.raises(LLMError, match="Could not reach the Gemini API"):
        await b.generate("S", USER, [])
    assert len(models.calls) == 3


async def test_unexpected_sdk_error_is_wrapped():
    b, _, _ = backend(RuntimeError("weird"))
    with pytest.raises(LLMError, match="Unexpected error"):
        await b.generate("S", USER, [])


async def test_empty_and_blocked_replies():
    b, _, _ = backend(types.GenerateContentResponse(candidates=[], prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason="SAFETY")))
    with pytest.raises(LLMError, match="blocked: .*SAFETY"):
        await b.generate("S", USER, [])
    b, _, _ = backend(response(finish="SAFETY"))
    with pytest.raises(LLMError, match="empty reply .*SAFETY"):
        await b.generate("S", USER, [])


async def test_malformed_function_call_is_retried():
    b, models, _ = backend(response(finish="MALFORMED_FUNCTION_CALL"), response(types.Part(text="ok")))
    assert (await b.generate("S", USER, [])).text == "ok" and len(models.calls) == 2


# ---------- configuration ----------
def test_api_key_comes_from_environment_only(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("agent.os.getenv", lambda name, default=None: {"GEMINI_API_KEY": ""}.get(name, default))
    with pytest.raises(AgentConfigError):
        get_api_key()
    monkeypatch.setattr("agent.os.getenv", lambda name, default=None: {"GEMINI_API_KEY": "abc123"}.get(name, default))
    assert get_api_key() == "abc123"


def test_model_is_configurable_through_environment(monkeypatch):
    import agent
    monkeypatch.setenv("GEMINI_MODEL", "my-custom-model")
    assert agent.get_model() == "my-custom-model"
    monkeypatch.delenv("GEMINI_MODEL")
    assert agent.get_model() == agent.DEFAULT_MODEL


def test_backend_requires_a_key_when_no_client_is_injected():
    with pytest.raises(AgentConfigError):
        GeminiBackend("", "m")
