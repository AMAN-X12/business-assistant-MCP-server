"""AI-powered business assistant: Gemini (LLM) + MCP client (tools).

THE LIFECYCLE OF ONE QUESTION
  1. The user asks a question.
  2. The agent sends it to Gemini together with the tools DISCOVERED from the MCP server
     (name, description, input schema). Gemini never sees the database.
  3. Gemini replies either with text (done) or with one or more "function calls".
  4. For every function call the agent runs the tool through the MCP client
     (mcp_client.py -> mcp_server.py -> SQLite).
  5. The real tool results are sent back to Gemini as "function responses".
  6. Steps 3-5 repeat (Gemini may chain several tools) until Gemini answers in text.
  7. That text is shown to the user.

The LLM can only learn inventory facts through step 4. The system prompt forbids guessing,
and the tool results are the only data source it is given.

Run it:
    python agent.py                       # interactive chat
    python agent.py "Which products have low stock?"
    python agent.py -v                    # also show every step (LLM requests, tool calls, results)
    python agent.py --list-models         # ask YOUR API key which Gemini models it can use

Settings come from environment variables / .env (see .env.example):
    GEMINI_API_KEY   your API key (never put it in code)
    GEMINI_MODEL     model id, e.g. gemini-flash-latest
"""

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from mcp.types import Tool

from mcp_client import (
    InvalidToolArgumentsError,
    MCPClient,
    MCPClientError,
    NotConnectedError,
    ServerConnectionError,
    UnknownToolError,
    forward_env,
    schema_types,
)

PROJECT_ROOT = Path(__file__).resolve().parent
load_dotenv(PROJECT_ROOT / ".env")  # does nothing if .env is missing; real env vars win

DEFAULT_MODEL = "gemini-flash-latest"
MAX_QUESTION_CHARS = 2000
MAX_TOOL_ROUNDS = 6          # LLM <-> tool round trips allowed for ONE question
MAX_CALLS_PER_ROUND = 5      # tool calls honoured within one round
MAX_HISTORY_TURNS = 6        # previous questions remembered for follow-ups


# --------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------
class AgentError(Exception):
    """Base class for agent problems that are safe to show to the user."""


class AgentConfigError(AgentError):
    """A required setting (API key) is missing."""


class LLMError(AgentError):
    """The LLM could not give an answer (auth, quota, outage, blocked or empty reply...)."""

    def __init__(self, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class AgentConnectionError(AgentError):
    """The MCP server is unreachable and reconnecting did not help."""


# --------------------------------------------------------------------------------------
# Provider-neutral conversation objects (the agent loop only uses these)
# --------------------------------------------------------------------------------------
@dataclass
class ToolCall:
    name: str
    arguments: dict
    id: str | None = None


@dataclass
class ToolOutcome:
    call: ToolCall
    content: dict          # {"result": ...} or {"error": "..."}  - what the LLM gets back
    is_error: bool = False
    duration_ms: int = 0


@dataclass
class Message:
    role: str                                   # "user" | "model" | "tool"
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)   # role == "model"
    outcomes: list[ToolOutcome] = field(default_factory=list)  # role == "tool"
    raw: Any = None                             # provider-specific original (kept for the provider)


class LLMBackend(Protocol):
    """Anything that can take the conversation + tools and return the model's next message."""

    model_name: str

    async def generate(self, system_prompt: str, messages: list[Message], tools: list[Tool]) -> Message: ...


@dataclass
class ToolTrace:
    name: str
    arguments: dict
    is_error: bool
    duration_ms: int
    preview: str


@dataclass
class AgentAnswer:
    text: str
    tool_traces: list[ToolTrace]
    rounds: int
    seconds: float
    complete: bool = True   # False if the tool-round limit stopped the loop


# --------------------------------------------------------------------------------------
# MCP tool schema -> Gemini function declarations
# --------------------------------------------------------------------------------------
def to_gemini_schema(schema: dict, defs: dict | None = None) -> dict:
    """Convert a JSON Schema (from MCP) to the OpenAPI subset Gemini accepts.

    Gemini has no `anyOf: [X, null]`, `default` or `title`, so: nullable unions become
    `nullable: true`, defaults are mentioned in the description, titles are dropped.
    """
    defs = defs if defs is not None else schema.get("$defs", {})
    if "$ref" in schema:
        target = defs.get(schema["$ref"].split("/")[-1], {})
        schema = {**target, **{k: v for k, v in schema.items() if k != "$ref"}}

    nullable = False
    if "anyOf" in schema:
        options = [o for o in schema["anyOf"] if o.get("type") != "null"]
        nullable = len(options) != len(schema["anyOf"])
        base = options[0] if options else {"type": "string"}
        schema = {**base, **{k: v for k, v in schema.items() if k != "anyOf"}}

    kind = schema.get("type")
    if isinstance(kind, list):
        nullable = nullable or "null" in kind
        kind = next((k for k in kind if k != "null"), "string")

    out: dict = {"type": kind or "string"}
    description = schema.get("description", "")
    if schema.get("default") is not None:
        description = f"{description} (default: {schema['default']})".strip()
    if description:
        out["description"] = description
    if nullable:
        out["nullable"] = True
    for key in ("enum", "pattern", "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems"):
        if key in schema:
            out[key] = schema[key]
    if kind == "object":
        props = {name: to_gemini_schema(spec, defs) for name, spec in schema.get("properties", {}).items()}
        out["properties"] = props
        required = [name for name in schema.get("required", []) if name in props]
        if required:
            out["required"] = required
    if kind == "array" and "items" in schema:
        out["items"] = to_gemini_schema(schema["items"], defs)
    return out


def build_function_declarations(tools: list[Tool]) -> list[types.FunctionDeclaration]:
    """One Gemini FunctionDeclaration per MCP tool - built from whatever the server advertises."""
    declarations = []
    for tool in tools:
        schema = to_gemini_schema(tool.inputSchema or {})
        # A function without parameters must omit `parameters` entirely.
        parameters = types.Schema.model_validate(schema) if schema.get("properties") else None
        declarations.append(types.FunctionDeclaration(
            name=tool.name,
            description=" ".join((tool.description or tool.name).split()),
            parameters=parameters,
        ))
    return declarations


# --------------------------------------------------------------------------------------
# Gemini backend
# --------------------------------------------------------------------------------------
class GeminiBackend:
    """Talks to Gemini through the official `google-genai` SDK.

    Automatic function calling is switched OFF: WE run the tools (through MCP) and
    send the results back, so every step is visible and controlled.
    """

    def __init__(self, api_key: str, model: str, client: Any = None, temperature: float | None = None,
                 max_attempts: int = 3, sleep: Callable = asyncio.sleep, timeout_seconds: float = 60.0) -> None:
        if not api_key and client is None:
            raise AgentConfigError("GEMINI_API_KEY is not set.")
        self.model_name = model
        self.temperature = temperature
        self.max_attempts = max_attempts
        self._sleep = sleep
        self._client = client or genai.Client(
            api_key=api_key, http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000)))

    # ---- conversation -> Gemini contents ----
    @staticmethod
    def to_contents(messages: list[Message]) -> list[types.Content]:
        contents = []
        for msg in messages:
            if msg.role == "user":
                contents.append(types.Content(role="user", parts=[types.Part(text=msg.text)]))
            elif msg.role == "model":
                if msg.raw is not None:           # keep Gemini's own content (incl. thought signatures)
                    contents.append(msg.raw)
                    continue
                parts = [types.Part(text=msg.text)] if msg.text else []
                parts += [types.Part(function_call=types.FunctionCall(name=c.name, args=c.arguments, id=c.id))
                          for c in msg.tool_calls]
                contents.append(types.Content(role="model", parts=parts))
            elif msg.role == "tool":
                parts = [types.Part(function_response=types.FunctionResponse(
                            name=o.call.name, response=o.content, id=o.call.id)) for o in msg.outcomes]
                contents.append(types.Content(role="user", parts=parts))
        return contents

    # ---- Gemini response -> neutral Message ----
    @staticmethod
    def parse_response(response: Any) -> Message:
        candidates = getattr(response, "candidates", None)
        if not candidates:
            feedback = getattr(response, "prompt_feedback", None)
            reason = getattr(feedback, "block_reason", None)
            raise LLMError(f"Gemini returned no answer{f' (blocked: {reason})' if reason else ''}.")
        candidate = candidates[0]
        content = candidate.content
        finish = getattr(candidate.finish_reason, "name", str(candidate.finish_reason))
        if content is None or not content.parts:
            raise LLMError(f"Gemini returned an empty reply (finish reason: {finish}).",
                           retryable=finish in ("MALFORMED_FUNCTION_CALL", "OTHER", "FINISH_REASON_UNSPECIFIED"))
        text = "".join(p.text for p in content.parts if p.text and not p.thought)
        calls = [ToolCall(name=p.function_call.name, arguments=dict(p.function_call.args or {}), id=p.function_call.id)
                 for p in content.parts if p.function_call]
        return Message(role="model", text=text, tool_calls=calls, raw=content)

    # ---- the API call, with error handling ----
    async def generate(self, system_prompt: str, messages: list[Message], tools: list[Tool]) -> Message:
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            tools=[types.Tool(function_declarations=build_function_declarations(tools))] if tools else None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            temperature=self.temperature,
        )
        contents = self.to_contents(messages)

        last_error: LLMError | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = await self._client.aio.models.generate_content(
                    model=self.model_name, contents=contents, config=config)
                return self.parse_response(response)
            except LLMError as exc:
                if not exc.retryable:
                    raise
                last_error = exc
            except genai_errors.APIError as exc:
                last_error = self._translate_api_error(exc)
                if not last_error.retryable:
                    raise last_error from exc
            except (httpx.TransportError, TimeoutError, ConnectionError) as exc:
                last_error = LLMError(f"Could not reach the Gemini API ({type(exc).__name__}). Check your internet connection.",
                                      retryable=True)
            except Exception as exc:  # noqa: BLE001 - never leak raw SDK errors to the user
                raise LLMError(f"Unexpected error from the Gemini SDK: {type(exc).__name__}: {exc}") from exc
            if attempt < self.max_attempts:
                await self._sleep(2 ** attempt)   # 2s, 4s ...
        raise last_error  # type: ignore[misc]

    def _translate_api_error(self, exc: genai_errors.APIError) -> LLMError:
        code = getattr(exc, "code", None)
        detail = getattr(exc, "message", None) or str(exc)
        if code in (401, 403) or (code == 400 and "api key" in detail.lower()):
            return LLMError("Gemini rejected the API key. Check GEMINI_API_KEY (and that the key is enabled).")
        if code == 404:
            return LLMError(f"Gemini model '{self.model_name}' was not found for this key. "
                            "Run `python agent.py --list-models` and set GEMINI_MODEL.")
        if code == 429:
            return LLMError("Gemini rate limit or quota reached. Wait a bit (free tiers are limited) and try again.",
                            retryable=True)
        if isinstance(code, int) and code >= 500:
            return LLMError("The Gemini service is temporarily unavailable.", retryable=True)
        return LLMError(f"Gemini rejected the request ({code}): {detail[:300]}")


# --------------------------------------------------------------------------------------
# The agent
# --------------------------------------------------------------------------------------
def build_system_prompt(today: date | None = None) -> str:
    today = today or date.today()
    return f"""You are the inventory and sales assistant for a small electronics business.
Today's date is {today.isoformat()} ({today.strftime('%A')}).

You can only learn business facts by calling the provided tools, which read the company database.

STRICT RULES
1. Never state or estimate any product, price, stock quantity, threshold or sales figure unless it
   appears in a tool result from THIS conversation. Do not use memory, general knowledge or guesses for these facts.
2. For every question about products, stock, prices or sales, call the appropriate tool(s) first.
   You may call several tools, one after another, when one question needs it.
3. Quote numbers exactly as the tools return them. Prices and revenue are in dollars. If you add numbers
   together (for example total units), add only values that the tools returned and show what you added.
   If a result says `truncated` is true, the list is only partial: never total, rank or compare using it.
   Call the tool again with a larger limit (or a narrower query), or tell the user the list is partial.
4. If a tool returns no data, an empty list or an error, say so plainly. Never fill the gap with invented data.
   If an error message explains how to fix the call (for example "use a product_id"), correct it and retry.
5. If the available tools cannot answer the question (for example profit, customers, supplier data, or
   changing stock), say that this information is not available. You can only read data; you cannot change it.
6. Convert relative dates such as "today" or "this month" into YYYY-MM-DD using today's date above.
7. Keep answers short and clear. For lists, give product names with the relevant numbers.
8. For greetings or questions unrelated to the business, reply briefly and politely without using tools."""


def _summarize(data: Any, limit: int = 140) -> str:
    """Short one-line description of a tool result for the log."""
    if isinstance(data, dict):
        parts = []
        for key, value in data.items():
            if isinstance(value, list):
                parts.append(f"{key}=[{len(value)} items]")
            elif isinstance(value, dict):
                parts.append(f"{key}={{...}}")
            else:
                parts.append(f"{key}={value}")
        text = ", ".join(parts)
    else:
        text = str(data)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def normalize_arguments(tool: Tool, arguments: dict) -> dict:
    """Tidy up what an LLM sends: 2.0 -> 2 for integer parameters, drop nulls for non-nullable ones."""
    properties = (tool.inputSchema or {}).get("properties", {})
    cleaned = {}
    for name, value in arguments.items():
        types_ = schema_types(properties.get(name, {}))
        if value is None and types_ and "null" not in types_:
            continue
        if isinstance(value, float) and value.is_integer() and "integer" in types_ and "number" not in types_:
            value = int(value)
        cleaned[name] = value
    return cleaned


class InventoryAgent:
    """Runs the question -> tools -> answer loop. Provider-neutral: any LLMBackend works."""

    def __init__(self, mcp: MCPClient, llm: LLMBackend, on_event: Callable[[str], None] | None = None,
                 max_tool_rounds: int = MAX_TOOL_ROUNDS, max_history_turns: int = MAX_HISTORY_TURNS) -> None:
        self.mcp = mcp
        self.llm = llm
        self.on_event = on_event
        self.max_tool_rounds = max_tool_rounds
        self.max_history_turns = max_history_turns
        self._turns: list[list[Message]] = []   # completed questions, for follow-up context

    def clear_history(self) -> None:
        self._turns.clear()

    def _log(self, tag: str, message: str) -> None:
        if self.on_event:
            self.on_event(f"[{tag:<5}] {message}")

    def _window(self) -> list[Message]:
        recent = self._turns[-self.max_history_turns:] if self.max_history_turns > 0 else []
        return [m for turn in recent for m in turn]

    # ---- MCP connection safety ----
    async def _reconnect(self) -> None:
        self._log("mcp", "connection problem - restarting the MCP server connection")
        try:
            await self.mcp.aclose()
            await self.mcp.connect()
        except (ServerConnectionError, MCPClientError) as exc:
            raise AgentConnectionError(
                f"Cannot reach the inventory MCP server ({exc}). Check that the database exists "
                "(python scripts/seed_db.py) and try again.") from exc

    async def _ensure_connected(self) -> None:
        # Never talk to the LLM without tools: it could start answering from imagination.
        if not self.mcp.is_connected or not self.mcp.tools:
            await self._reconnect()
            if not self.mcp.tools:
                raise AgentConnectionError("The MCP server did not advertise any tools, so I cannot answer reliably.")

    # ---- one tool call ----
    async def _run_tool_call(self, call: ToolCall) -> ToolOutcome:
        self._log("mcp", f"-> {call.name}({json.dumps(call.arguments, ensure_ascii=False)})")
        started = time.monotonic()
        outcome: ToolOutcome | None = None
        for attempt in (1, 2):
            try:
                tool = self.mcp.get_tool(call.name)
                result = await self.mcp.call_tool(call.name, normalize_arguments(tool, call.arguments))
                content = {"error": result.error_message} if result.is_error else {"result": result.data if result.data is not None else result.text}
                outcome = ToolOutcome(call, content, is_error=result.is_error)
                break
            except (UnknownToolError, InvalidToolArgumentsError) as exc:
                # The model made a bad call: tell it, so it can correct itself.
                outcome = ToolOutcome(call, {"error": str(exc)}, is_error=True)
                break
            except (ServerConnectionError, NotConnectedError) as exc:
                if attempt == 2:
                    raise AgentConnectionError(f"Lost connection to the inventory server while running {call.name}: {exc}") from exc
                await self._reconnect()
        if outcome is None:  # defensive: the loop above always sets it or raises
            raise AgentConnectionError(f"Could not run {call.name}.")
        outcome.duration_ms = int((time.monotonic() - started) * 1000)
        status = "ERROR" if outcome.is_error else "ok"
        detail = outcome.content.get("error") or _summarize(outcome.content.get("result"))
        self._log("mcp", f"<- {status} in {outcome.duration_ms} ms: {detail}")
        return outcome

    # ---- the main loop ----
    async def ask(self, question: str) -> AgentAnswer:
        question = (question or "").strip()
        if not question:
            raise AgentError("Please type a question.")
        if len(question) > MAX_QUESTION_CHARS:
            raise AgentError(f"Question is too long ({len(question)} characters; the limit is {MAX_QUESTION_CHARS}).")

        await self._ensure_connected()
        started = time.monotonic()
        self._log("agent", f'question: "{question}"')
        new_messages = [Message(role="user", text=question)]
        traces: list[ToolTrace] = []
        system_prompt = build_system_prompt()

        for round_no in range(1, self.max_tool_rounds + 1):
            history = self._window() + new_messages
            self._log("agent", f"round {round_no}: asking {self.llm.model_name} "
                               f"({len(history)} messages, {len(self.mcp.tools)} tools offered)")
            reply = await self.llm.generate(system_prompt, history, self.mcp.tools)
            new_messages.append(reply)

            if not reply.tool_calls:
                text = reply.text.strip() or "I could not produce an answer. Please try rephrasing your question."
                self._log("agent", f"round {round_no}: final answer ({len(text)} chars)")
                self._turns.append(new_messages)
                return AgentAnswer(text, traces, round_no, time.monotonic() - started)

            names = ", ".join(c.name for c in reply.tool_calls)
            self._log("agent", f"round {round_no}: model requested {len(reply.tool_calls)} tool call(s): {names}")
            outcomes = []
            for index, call in enumerate(reply.tool_calls):
                if index >= MAX_CALLS_PER_ROUND:   # every call needs a response, so refuse the extras explicitly
                    outcome = ToolOutcome(call, {"error": f"Skipped: at most {MAX_CALLS_PER_ROUND} tool calls per step."}, True)
                else:
                    outcome = await self._run_tool_call(call)
                outcomes.append(outcome)
                traces.append(ToolTrace(call.name, call.arguments, outcome.is_error, outcome.duration_ms,
                                        outcome.content.get("error") or _summarize(outcome.content.get("result"))))
            new_messages.append(Message(role="tool", outcomes=outcomes))

        self._log("agent", f"stopped: reached the limit of {self.max_tool_rounds} tool rounds")
        text = (f"I could not finish answering within {self.max_tool_rounds} tool steps. "
                "Please try a more specific question.")
        return AgentAnswer(text, traces, self.max_tool_rounds, time.monotonic() - started, complete=False)


# --------------------------------------------------------------------------------------
# Command-line chat
# --------------------------------------------------------------------------------------
def get_api_key() -> str:
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not key or key == "your-key-here":
        raise AgentConfigError("GEMINI_API_KEY is not set. Copy .env.example to .env and add your key "
                               "(get one at https://aistudio.google.com/apikey).")
    return key


def get_model() -> str:
    return os.getenv("GEMINI_MODEL", "").strip() or DEFAULT_MODEL


def get_temperature() -> float | None:
    raw = os.getenv("GEMINI_TEMPERATURE", "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        raise AgentConfigError(f"GEMINI_TEMPERATURE must be a number (got {raw!r}).") from None


def list_models(api_key: str) -> list[str]:
    client = genai.Client(api_key=api_key)
    names = []
    for model in client.models.list():
        actions = getattr(model, "supported_actions", None) or []
        if "generateContent" in actions:
            names.append((model.name or "").removeprefix("models/"))
    return sorted(names)


HELP = """Commands:  /tools  list MCP tools   /verbose  toggle step logs   /clear  forget the conversation   /exit  quit"""
EXAMPLES = ["How many laptops are available?", "Which products have low stock?", "What were our total sales today?",
            "Show me the details of product ID 2.", "Which product generated the highest revenue?"]


def format_trace(traces: list[ToolTrace]) -> str:
    if not traces:
        return "  [no tools were used - this answer did not come from the database]"
    used = ", ".join(f"{t.name}{' (error)' if t.is_error else ''}" for t in traces)
    return f"  [tools used: {used}]"


async def chat_loop(agent: InventoryAgent, verbose_state: dict) -> None:
    print("Inventory & Sales Assistant. Ask about products, stock and sales.")
    print(HELP)
    print("Examples:\n  " + "\n  ".join(EXAMPLES) + "\n")
    while True:
        try:
            line = (await asyncio.to_thread(input, "You> ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        if line in ("/exit", "/quit"):
            return
        if line == "/help":
            print(HELP)
        elif line == "/clear":
            agent.clear_history()
            print("Conversation cleared.")
        elif line == "/verbose":
            verbose_state["on"] = not verbose_state["on"]
            print(f"Step logs {'ON' if verbose_state['on'] else 'OFF'}.")
        elif line == "/tools":
            for tool in agent.mcp.tools:
                print(f"  {tool.name} - {(tool.description or '').strip().split(chr(10))[0]}")
        else:
            await answer_once(agent, line)


async def answer_once(agent: InventoryAgent, question: str) -> bool:
    try:
        answer = await agent.ask(question)
    except AgentError as exc:
        print(f"Assistant> Sorry - {exc}\n")
        return False
    except Exception as exc:  # noqa: BLE001 - one unexpected error must not end the whole chat session
        print(f"Assistant> Sorry - an unexpected error occurred ({type(exc).__name__}: {exc}). "
              "Run with -v for details; the conversation is still open.\n")
        return False
    print(f"\nAssistant> {answer.text}\n{format_trace(answer.tool_traces)}\n")
    return answer.complete


async def run(args: argparse.Namespace) -> int:
    api_key = get_api_key()
    model = args.model or get_model()
    verbose_state = {"on": args.verbose}
    env = forward_env("DB_PATH", "LOG_LEVEL")
    log = lambda line: print(line, file=sys.stderr) if verbose_state["on"] else None  # noqa: E731

    async with MCPClient(env=env) as mcp:
        print(f"Connected to MCP server '{mcp.server_name}' with {len(mcp.tools)} tools. Model: {model}\n", file=sys.stderr)
        backend = GeminiBackend(api_key, model, temperature=get_temperature())
        agent = InventoryAgent(mcp, backend, on_event=log)
        if args.question:
            return 0 if await answer_once(agent, " ".join(args.question)) else 1
        await chat_loop(agent, verbose_state)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Gemini-powered inventory & sales assistant (uses MCP tools).")
    parser.add_argument("question", nargs="*", help="ask one question and exit (omit for interactive chat)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show every step (LLM requests, tool calls, results)")
    parser.add_argument("--model", help="Gemini model id (default: GEMINI_MODEL from .env)")
    parser.add_argument("--list-models", action="store_true", help="list Gemini models your API key can use, then exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.list_models:
            for name in list_models(get_api_key()):
                print(name)
            return 0
        return asyncio.run(run(args))
    except AgentError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except MCPClientError as exc:
        print(f"ERROR: could not use the MCP server: {exc}", file=sys.stderr)
        return 1
    except genai_errors.APIError as exc:
        print(f"ERROR: Gemini API error ({getattr(exc, 'code', '?')}): {getattr(exc, 'message', exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
