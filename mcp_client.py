"""MCP client for the Business Inventory & Sales assistant (official MCP Python SDK).

This file is the CLIENT side only. It knows nothing about the inventory database or
the server's code: it starts a server as a subprocess, talks to it over STDIO using
the MCP protocol, and discovers the available tools at runtime (nothing is hard-coded).

As a library (this is how the LLM assistant will use it in a later phase):

    async with MCPClient() as client:              # connect + handshake + tool discovery
        for tool in client.tools: ...              # discovered from the server
        result = await client.call_tool("check_stock", {"product_id": 7})
        print(format_result(result))
    # leaving the block closes the session and stops the server process

From the command line:

    python mcp_client.py list                      # show tools, descriptions, parameters
    python mcp_client.py list --schema             # ...plus the full JSON input schemas
    python mcp_client.py call check_stock product_id=7
    python mcp_client.py call search_products query=mouse limit=3
    python mcp_client.py call get_sales_summary --json '{"start_date": "2026-12-01"}'

Error model (important for the LLM agent later):
  * The tool ran but reported a problem (unknown product, bad date...)  -> returned as a
    ToolResult with is_error=True. This is data an LLM can read and react to.
  * The CALL itself is wrong (unknown tool, missing/unknown/wrongly typed argument) -> raises
    InvalidToolArgumentsError / UnknownToolError before anything is sent to the server.
  * The connection is the problem (cannot start, timeout, server died) -> raises
    ServerConnectionError.
"""

import argparse
import asyncio
import difflib
import json
import logging
import os
import sys
import textwrap
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio  # installed together with the mcp package
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, Tool

logger = logging.getLogger("mcp_client")

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_SERVER_SCRIPT = PROJECT_ROOT / "mcp_server.py"

# JSON-RPC error codes used by the SDK when a connection closes or a request times out.
CODE_CONNECTION_CLOSED = -32000
CODE_REQUEST_TIMEOUT = 408


def forward_env(*names: str) -> dict[str, str] | None:
    """Pick the named variables from this process's environment, to pass on to the server.

    The MCP SDK starts servers with a trimmed environment (no secrets, no custom settings), so
    anything the server needs, such as DB_PATH, must be forwarded explicitly - and nothing else.
    """
    found = {name: os.environ[name] for name in names if name in os.environ}
    return found or None


# --------------------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------------------
class MCPClientError(Exception):
    """Base class for every error raised by this client."""


class ServerConnectionError(MCPClientError):
    """Cannot start/connect to the server, a timeout happened, or the connection was lost."""


class NotConnectedError(MCPClientError):
    """The client is not connected (connect() was not called, or it was already closed)."""


class UnknownToolError(MCPClientError):
    """The requested tool name was not advertised by the server."""


class InvalidToolArgumentsError(MCPClientError):
    """The arguments do not match the tool's input schema."""


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ToolResult:
    """What a tool call returned, in an easy-to-use shape."""

    tool: str
    arguments: dict
    is_error: bool                 # True = the server reported an error for this call
    data: dict | None = None       # structured result (parsed JSON), if the tool provided one
    text: str = ""                 # the text version of the result / the error message

    @property
    def error_message(self) -> str:
        """The error text without the SDK's 'Error executing tool X:' prefix."""
        prefix = f"Error executing tool {self.tool}: "
        return self.text[len(prefix):] if self.text.startswith(prefix) else self.text

    def to_text(self) -> str:
        """Compact text suitable for sending to an LLM as a tool result."""
        if self.is_error:
            return self.error_message
        return json.dumps(self.data, ensure_ascii=False) if self.data is not None else self.text


def result_text(result: CallToolResult) -> str:
    """Join all text blocks of a raw SDK result."""
    return "\n".join(block.text for block in result.content if getattr(block, "type", "") == "text")


def _build_result(tool: str, arguments: dict, raw: CallToolResult) -> ToolResult:
    text = result_text(raw)
    data = raw.structuredContent
    if data is None and not raw.isError and text.lstrip().startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
    return ToolResult(tool=tool, arguments=arguments, is_error=bool(raw.isError), data=data, text=text)


# --------------------------------------------------------------------------------------
# Argument checking against the tool's JSON input schema (discovered, not hard-coded)
# --------------------------------------------------------------------------------------
def schema_types(spec: dict) -> list[str]:
    """All JSON types a parameter accepts, e.g. ['integer', 'null'] for `int | None`."""
    if "anyOf" in spec:
        types: list[str] = []
        for option in spec["anyOf"]:
            types.extend(schema_types(option))
        return types
    kind = spec.get("type")
    if isinstance(kind, list):
        return list(kind)
    return [kind] if kind else []


def _matches_type(value: Any, json_type: str) -> bool:
    if json_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if json_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return {
        "string": isinstance(value, str),
        "boolean": isinstance(value, bool),
        "array": isinstance(value, list),
        "object": isinstance(value, dict),
        "null": value is None,
    }.get(json_type, True)  # unknown type keyword: do not block, the server decides


def validate_arguments(tool: Tool, arguments: dict | None) -> dict:
    """Check required / unknown / wrongly typed arguments. Returns the arguments to send."""
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise InvalidToolArgumentsError(f"Arguments for '{tool.name}' must be a JSON object (dict).")

    schema = tool.inputSchema or {}
    properties: dict = schema.get("properties", {})
    problems = []

    missing = [name for name in schema.get("required", []) if name not in arguments]
    if missing:
        problems.append(f"missing required argument(s): {', '.join(missing)}")

    unknown = [name for name in arguments if name not in properties]
    if unknown:
        valid = ", ".join(properties) or "none"
        problems.append(f"unknown argument(s): {', '.join(unknown)} (valid: {valid})")

    for name, value in arguments.items():
        types = schema_types(properties.get(name, {}))
        if types and not any(_matches_type(value, t) for t in types):
            problems.append(f"'{name}' should be {' or '.join(types)}, got {type(value).__name__} ({value!r})")

    if problems:
        raise InvalidToolArgumentsError(f"Invalid call to '{tool.name}': " + "; ".join(problems) + ".")
    return arguments


# --------------------------------------------------------------------------------------
# Exceptions from the SDK arrive as nested ExceptionGroups; dig out the real cause.
# --------------------------------------------------------------------------------------
def _leaf_exceptions(exc: BaseException):
    children = getattr(exc, "exceptions", None)
    if children:
        for child in children:
            yield from _leaf_exceptions(child)
    else:
        yield exc


def describe_exception(exc: BaseException) -> str:
    leaf = next(_leaf_exceptions(exc))
    if isinstance(leaf, FileNotFoundError):
        return f"cannot start the server process: {leaf}"
    if isinstance(leaf, McpError) and leaf.error.code == CODE_CONNECTION_CLOSED:
        return "the server closed the connection (it may have crashed - see its error output)"
    return str(leaf) or type(leaf).__name__


# --------------------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------------------
class MCPClient:
    """Connects to one MCP server over stdio and calls its tools.

    Use it with `async with`, which guarantees the connection is closed and the server
    process is stopped, even when an error happens. Enter and leave the block in the
    same asyncio task.
    """

    def __init__(
        self,
        command: str | None = None,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | Path | None = None,
        connect_timeout: float = 15.0,
        call_timeout: float = 30.0,
    ) -> None:
        # Default: run the project's server with the same Python interpreter as the client.
        self.command = command or sys.executable
        self.args = list(args) if args is not None else [str(DEFAULT_SERVER_SCRIPT)]
        self.env = env  # extra environment variables for the server (merged with safe defaults)
        self.cwd = str(cwd) if cwd else str(PROJECT_ROOT)
        self.connect_timeout = connect_timeout
        self.call_timeout = call_timeout

        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self._tools: dict[str, Tool] = {}
        self._broken = False
        self.server_name: str | None = None
        self.server_version: str | None = None

    # ---- lifecycle ----
    async def __aenter__(self) -> "MCPClient":
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    @property
    def is_connected(self) -> bool:
        return self._session is not None and not self._broken

    @property
    def session(self) -> ClientSession:
        """The underlying SDK session (for advanced use and low-level tests)."""
        return self._require_session()

    def _require_session(self) -> ClientSession:
        if self._session is None or self._broken:
            raise NotConnectedError("Not connected to an MCP server. Use `async with MCPClient() as client:`.")
        return self._session

    async def connect(self) -> None:
        """Start the server, do the MCP handshake and discover its tools."""
        if self._session is not None:
            raise MCPClientError("Already connected.")

        script = Path(self.args[0]) if self.args and self.args[0].endswith(".py") else None
        if script is not None and not script.exists():
            raise ServerConnectionError(f"Cannot connect: server script not found: {script}")

        params = StdioServerParameters(command=self.command, args=self.args, env=self.env, cwd=self.cwd)
        stack = AsyncExitStack()
        self._broken = False
        try:
            read, write = await stack.enter_async_context(stdio_client(params))
            # No session-wide read timeout: it would also apply to initialize()/list_tools() and make a
            # short call_timeout break connecting. Start-up is bounded by connect_timeout below, tool calls
            # by call_timeout (passed per call in call_tool).
            session = await stack.enter_async_context(ClientSession(read, write))
            with anyio.fail_after(self.connect_timeout):
                init = await session.initialize()  # MCP handshake
                self._session = session
                self.server_name = init.serverInfo.name
                self.server_version = init.serverInfo.version
                await self._discover_tools()        # dynamic tool discovery
        except TimeoutError:
            await self._cleanup(stack)
            raise ServerConnectionError(
                f"Timed out after {self.connect_timeout:g}s while starting/connecting to the server."
            ) from None
        except MCPClientError:
            await self._cleanup(stack)
            raise
        except Exception as exc:
            await self._cleanup(stack)
            raise ServerConnectionError(f"Could not connect to the MCP server: {describe_exception(exc)}") from exc
        self._stack = stack

    async def aclose(self) -> None:
        """Close the session and stop the server process. Safe to call more than once."""
        stack, self._stack = self._stack, None
        self._session = None
        self._tools = {}
        if stack is not None:
            await self._cleanup(stack)

    async def _cleanup(self, stack: AsyncExitStack) -> None:
        """Close everything; never raise (cleanup errors are noise, e.g. after a crash)."""
        self._session = None
        try:
            await stack.aclose()
        except BaseException as exc:  # noqa: BLE001 - includes ExceptionGroup from the SDK
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            reason = describe_exception(exc)
            expected = self._broken or isinstance(exc, asyncio.CancelledError) or reason.startswith("Cancelled via cancel scope")
            logger.log(logging.DEBUG if expected else logging.WARNING, "Problem while closing the MCP connection: %s", reason)

    # ---- discovery ----
    async def refresh_tools(self) -> list[Tool]:
        """Ask the server again which tools it offers. Bounded by call_timeout."""
        try:
            with anyio.fail_after(self.call_timeout):
                return await self._discover_tools()
        except TimeoutError:
            self._broken = True
            raise ServerConnectionError(f"Tool discovery did not finish within {self.call_timeout:g}s.") from None

    async def _discover_tools(self) -> list[Tool]:
        """list_tools with pagination. The caller is responsible for any timeout."""
        session = self._require_session()
        tools: list[Tool] = []
        cursor: str | None = None
        try:
            while True:
                page = await session.list_tools(cursor=cursor)
                tools.extend(page.tools)
                cursor = page.nextCursor
                if not cursor:
                    break
        except TimeoutError:
            raise
        except Exception as exc:
            self._broken = True
            raise ServerConnectionError(f"Tool discovery failed: {describe_exception(exc)}") from exc
        self._tools = {tool.name: tool for tool in tools}
        return tools

    @property
    def tools(self) -> list[Tool]:
        """Tools discovered from the server (call refresh_tools() to re-discover)."""
        return list(self._tools.values())

    def get_tool(self, name: str) -> Tool:
        tool = self._tools.get(name)
        if tool is None:
            hint = difflib.get_close_matches(name, self._tools, n=1)
            suggestion = f" Did you mean '{hint[0]}'?" if hint else ""
            available = ", ".join(self._tools) or "none"
            raise UnknownToolError(f"The server has no tool named '{name}'.{suggestion} Available tools: {available}.")
        return tool

    # ---- calling ----
    async def call_tool(self, name: str, arguments: dict | None = None) -> ToolResult:
        """Call a discovered tool. See the module docstring for the error model."""
        session = self._require_session()
        tool = self.get_tool(name)                      # UnknownToolError
        arguments = validate_arguments(tool, arguments)  # InvalidToolArgumentsError
        try:
            raw = await session.call_tool(
                name, arguments, read_timeout_seconds=timedelta(seconds=self.call_timeout)
            )
        except McpError as exc:
            if exc.error.code == CODE_REQUEST_TIMEOUT:
                raise ServerConnectionError(f"Tool '{name}' did not answer within {self.call_timeout:g}s.") from exc
            self._broken = exc.error.code == CODE_CONNECTION_CLOSED
            raise ServerConnectionError(f"Calling '{name}' failed: {describe_exception(exc)}") from exc
        except Exception as exc:  # broken pipe, closed streams, ...
            self._broken = True
            raise ServerConnectionError(f"Lost connection to the server while calling '{name}': {describe_exception(exc)}") from exc
        return _build_result(name, arguments, raw)


# --------------------------------------------------------------------------------------
# Readable output
# --------------------------------------------------------------------------------------
def _param_type(spec: dict) -> str:
    types = schema_types(spec)
    return "|".join(dict.fromkeys(types)) if types else "any"


def format_tool(tool: Tool, show_schema: bool = False) -> str:
    """Name, description, parameters (and optionally the raw JSON schema) of one tool."""
    lines = [tool.name, "=" * len(tool.name)]
    description = " ".join((tool.description or "(no description)").split())
    lines.extend(textwrap.wrap(description, width=88, initial_indent="  ", subsequent_indent="  "))
    if tool.annotations and tool.annotations.readOnlyHint:
        lines.append("  [read-only]")

    schema = tool.inputSchema or {}
    properties: dict = schema.get("properties", {})
    required = set(schema.get("required", []))
    lines.append("  Parameters:" if properties else "  Parameters: none")
    for name, spec in properties.items():
        flag = "required" if name in required else "optional"
        extras = []
        if "default" in spec:
            extras.append(f"default {json.dumps(spec['default'])}")
        low, high = spec.get("minimum"), spec.get("maximum")
        if low is not None and high is not None:
            extras.append(f"range {low}-{high}")
        elif low is not None:
            extras.append(f"min {low}")
        elif high is not None:
            extras.append(f"max {high}")
        suffix = f" ({', '.join(extras)})" if extras else ""
        lines.append(f"    - {name}: {_param_type(spec)}, {flag}{suffix}")
        if spec.get("description"):
            lines.extend(textwrap.wrap(spec["description"], width=88, initial_indent="        ", subsequent_indent="        "))
    if show_schema:
        lines.append("  Input schema (JSON):")
        lines.extend("    " + line for line in json.dumps(schema, indent=2).splitlines())
    return "\n".join(lines)


def format_tools(tools: list[Tool], show_schema: bool = False) -> str:
    if not tools:
        return "The server did not advertise any tools."
    body = "\n\n".join(format_tool(tool, show_schema) for tool in tools)
    return f"{len(tools)} tool(s) discovered:\n\n{body}"


def _cell(value: Any, width: int = 34) -> str:
    text = "-" if value is None else str(value)
    return text if len(text) <= width else text[: width - 3] + "..."


def _table(rows: list[dict], max_rows: int) -> list[str]:
    columns = list(rows[0].keys())
    shown = rows[:max_rows]
    widths = [max(len(col), *(len(_cell(row.get(col))) for row in shown)) for col in columns]
    lines = [("  " + "  ".join(col.ljust(w) for col, w in zip(columns, widths))).rstrip(),
             "  " + "  ".join("-" * w for w in widths)]
    for row in shown:
        lines.append(("  " + "  ".join(_cell(row.get(col)).ljust(w) for col, w in zip(columns, widths))).rstrip())
    if len(rows) > max_rows:
        lines.append(f"  ... {len(rows) - max_rows} more row(s)")
    return lines


def format_result(result: ToolResult, max_rows: int = 25) -> str:
    """Human-friendly text: simple fields as `key: value`, lists of records as tables."""
    if result.is_error:
        return f"ERROR from '{result.tool}': {result.error_message}"
    if result.data is None:
        return result.text or "(empty result)"
    lines: list[str] = []
    for key, value in result.data.items():
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
            lines.append(f"{key} ({len(value)}):")
            lines.extend(_table(value, max_rows))
        elif isinstance(value, list) and not value:
            lines.append(f"{key}: (none)")
        elif isinstance(value, (dict, list)):
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        else:
            lines.append(f"{key}: {'-' if value is None else value}")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------
# Command-line interface
# --------------------------------------------------------------------------------------
def parse_cli_arguments(tool: Tool, pairs: list[str], json_text: str | None = None) -> dict:
    """Turn `key=value` pairs (and/or a --json object) into typed arguments using the tool's schema."""
    arguments: dict = {}
    if json_text:
        try:
            arguments = json.loads(json_text)
        except json.JSONDecodeError as exc:
            raise InvalidToolArgumentsError(f"--json is not valid JSON: {exc}") from exc
        if not isinstance(arguments, dict):
            raise InvalidToolArgumentsError("--json must be a JSON object, e.g. '{\"limit\": 5}'.")

    properties = (tool.inputSchema or {}).get("properties", {})
    for pair in pairs:
        if "=" not in pair:
            raise InvalidToolArgumentsError(f"Argument '{pair}' must look like key=value.")
        key, raw = pair.split("=", 1)
        arguments[key] = _coerce(raw, schema_types(properties.get(key, {})), key)
    return arguments


def _coerce(raw: str, types: list[str], key: str) -> Any:
    """Convert CLI text to the type the schema asks for (everything is text on a command line)."""
    if raw.lower() == "null" and "null" in types:
        return None
    for json_type in types:
        try:
            if json_type == "integer":
                return int(raw)
            if json_type == "number":
                return float(raw)
            if json_type == "boolean" and raw.lower() in ("true", "false"):
                return raw.lower() == "true"
        except ValueError:
            continue
    if "string" in types or not types:
        return raw
    raise InvalidToolArgumentsError(f"'{key}' expects {' or '.join(types)}, got {raw!r}.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Talk to the inventory MCP server.")
    parser.add_argument("--server", default=str(DEFAULT_SERVER_SCRIPT), help="path of the server script to start")
    parser.add_argument("--timeout", type=float, default=15.0, help="seconds to wait for the server to start")
    sub = parser.add_subparsers(dest="command", required=True)

    list_cmd = sub.add_parser("list", help="discover and display the server's tools")
    list_cmd.add_argument("--schema", action="store_true", help="also print each tool's JSON input schema")

    call_cmd = sub.add_parser("call", help="call one tool")
    call_cmd.add_argument("tool", help="tool name (see `list`)")
    call_cmd.add_argument("pairs", nargs="*", metavar="key=value", help="tool arguments")
    call_cmd.add_argument("--json", dest="json_text", help="arguments as a JSON object")
    call_cmd.add_argument("--raw", action="store_true", help="print the raw JSON result")
    return parser


async def run_cli(args: argparse.Namespace) -> int:
    # DB_PATH / LOG_LEVEL given on the command line or in the shell must reach the server process.
    async with MCPClient(args=[args.server], env=forward_env("DB_PATH", "LOG_LEVEL"), connect_timeout=args.timeout) as client:
        print(f"Connected to '{client.server_name}' v{client.server_version}\n", file=sys.stderr)
        if args.command == "list":
            print(format_tools(client.tools, show_schema=args.schema))
            return 0

        tool = client.get_tool(args.tool)
        arguments = parse_cli_arguments(tool, args.pairs, args.json_text)
        result = await client.call_tool(args.tool, arguments)
        if args.raw:
            print(json.dumps(result.data if result.data is not None else result.text, indent=2))
        else:
            print(format_result(result))
        return 2 if result.is_error else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(run_cli(args))
    except MCPClientError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
