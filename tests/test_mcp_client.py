"""Tests for mcp_client.py: discovery, calling, display, argument checks, failures and cleanup."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from mcp_client import (
    InvalidToolArgumentsError,
    MCPClient,
    MCPClientError,
    NotConnectedError,
    ServerConnectionError,
    UnknownToolError,
    ToolResult,
    format_result,
    format_tool,
    format_tools,
    parse_cli_arguments,
)

FAKES = Path(__file__).parent / "fake_servers"
ROOT = Path(__file__).resolve().parent.parent


def inventory_client(db_path, **kwargs):
    return MCPClient(env={"DB_PATH": str(db_path)}, **kwargs)


def fake_client(script, **kwargs):
    return MCPClient(args=[str(FAKES / script)], **kwargs)


# ---------- connection & dynamic discovery ----------
async def test_connect_and_discover_inventory_tools(db_path):
    async with inventory_client(db_path) as client:
        assert client.is_connected
        assert client.server_name == "inventory-assistant"
        assert {t.name for t in client.tools} == {
            "search_products", "get_product_details", "check_stock", "get_low_stock_products", "get_sales_summary"}


async def test_tools_are_discovered_not_hardcoded():
    """Same client class, completely different server -> completely different tools."""
    async with fake_client("echo_server.py") as client:
        names = {t.name for t in client.tools}
        assert names == {"echo", "shout", "env_keys", "die"}
        assert "search_products" not in names
        result = await client.call_tool("echo", {"text": "hi", "times": 3})
        assert result.data == {"echoed": "hi hi hi"}


async def test_refresh_tools(db_path):
    async with inventory_client(db_path) as client:
        tools = await client.refresh_tools()
        assert len(tools) == 5


# ---------- calling tools ----------
async def test_call_tool_returns_structured_result(db_path):
    async with inventory_client(db_path) as client:
        result = await client.call_tool("check_stock", {"product_id": 7})
    assert not result.is_error
    assert result.data["product_name"] == "Google Pixel 8" and result.data["in_stock"] is False
    assert result.tool == "check_stock" and result.arguments == {"product_id": 7}


async def test_call_without_arguments(db_path):
    async with inventory_client(db_path) as client:
        assert (await client.call_tool("get_low_stock_products")).data["count"] == 9
        assert (await client.call_tool("get_low_stock_products", {})).data["count"] == 9


async def test_tool_reported_error_is_a_result_not_an_exception(db_path):
    async with inventory_client(db_path) as client:
        result = await client.call_tool("get_product_details", {"product_id": 9999})
        assert result.is_error and result.data is None
        assert result.error_message == "No product found with product_id 9999."
        assert result.to_text() == result.error_message
        # the connection is still healthy afterwards
        assert (await client.call_tool("get_product_details", {"product_id": 1})).is_error is False


# ---------- invalid calls are caught by the client ----------
async def test_unknown_tool_with_suggestion(db_path):
    async with inventory_client(db_path) as client:
        with pytest.raises(UnknownToolError, match="Did you mean 'check_stock'"):
            await client.call_tool("check_stok", {"product_id": 1})
        with pytest.raises(UnknownToolError, match="Available tools"):
            await client.call_tool("zzz")


@pytest.mark.parametrize("tool, args, fragment", [
    ("get_product_details", {}, "missing required argument"),
    ("get_product_details", {"product_id": "7"}, "should be integer"),
    ("get_product_details", {"product_id": True}, "should be integer"),
    ("get_product_details", {"product_id": 7, "colour": "red"}, "unknown argument"),
    ("search_products", {"query": 5}, "should be string"),
    ("search_products", {"query": "x", "limit": 2.5}, "should be integer"),
    ("check_stock", {"product_id": None, "product_name": ["a"]}, "product_name"),
])
async def test_invalid_arguments_rejected_before_sending(db_path, tool, args, fragment):
    async with inventory_client(db_path) as client:
        with pytest.raises(InvalidToolArgumentsError, match=fragment):
            await client.call_tool(tool, args)


async def test_nullable_and_optional_arguments_accepted(db_path):
    async with inventory_client(db_path) as client:
        r = await client.call_tool("check_stock", {"product_id": None, "product_name": "Google Pixel 8"})
        assert r.data["product_id"] == 7
        r = await client.call_tool("get_sales_summary", {"start_date": None})
        assert r.data["total_transactions"] == 150


async def test_non_dict_arguments_rejected(db_path):
    async with inventory_client(db_path) as client:
        with pytest.raises(InvalidToolArgumentsError):
            await client.call_tool("check_stock", ["product_id", 1])


# ---------- display ----------
async def test_format_tools_shows_names_descriptions_parameters(db_path):
    async with inventory_client(db_path) as client:
        text = format_tools(client.tools)
        tool = client.get_tool("search_products")
    assert "5 tool(s) discovered" in text
    for name in ("search_products", "get_product_details", "check_stock", "get_low_stock_products", "get_sales_summary"):
        assert name in text
    one = format_tool(tool)
    assert "query: string, required" in one and "limit: integer, optional (default 10, range 1-50)" in one
    assert "Input schema" not in one and '"properties"' in format_tool(tool, show_schema=True)


async def test_format_result_renders_simple_fields_and_tables(db_path):
    async with inventory_client(db_path) as client:
        table = format_result(await client.call_tool("get_low_stock_products"))
        simple = format_result(await client.call_tool("check_stock", {"product_id": 7}))
        error = format_result(await client.call_tool("get_product_details", {"product_id": 9999}))
        empty = format_result(await client.call_tool("search_products", {"query": "zzz"}))
    assert "products (9):" in table and "Google Pixel 8" in table and "product_name" in table
    assert "product_name: Google Pixel 8" in simple and "in_stock: False" in simple
    assert error.startswith("ERROR from 'get_product_details': No product found")
    assert "products: (none)" in empty


def test_format_result_truncates_long_tables():
    rows = [{"n": i} for i in range(40)]
    text = format_result(ToolResult("t", {}, False, data={"rows": rows}), max_rows=5)
    assert "... 35 more row(s)" in text


# ---------- not connected ----------
async def test_call_before_connect_and_after_close(db_path):
    client = inventory_client(db_path)
    with pytest.raises(NotConnectedError):
        await client.call_tool("check_stock", {"product_id": 1})
    async with client:
        pass
    assert not client.is_connected
    with pytest.raises(NotConnectedError):
        await client.call_tool("check_stock", {"product_id": 1})
    await client.aclose()  # closing twice is harmless


async def test_cannot_connect_twice(db_path):
    async with inventory_client(db_path) as client:
        with pytest.raises(MCPClientError, match="Already connected"):
            await client.connect()


# ---------- connection failures ----------
async def test_missing_server_script():
    with pytest.raises(ServerConnectionError, match="server script not found"):
        async with MCPClient(args=["/definitely/not/here.py"]):
            pass


async def test_missing_command():
    with pytest.raises(ServerConnectionError, match="cannot start the server process"):
        async with MCPClient(command="/no/such/binary", args=[]):
            pass


async def test_server_that_exits_immediately():
    with pytest.raises(ServerConnectionError, match="closed the connection"):
        async with fake_client("exit_immediately.py"):
            pass


async def test_server_that_never_answers_times_out():
    started = time.monotonic()
    with pytest.raises(ServerConnectionError, match="Timed out after 1s"):
        async with fake_client("hang_forever.py", connect_timeout=1):
            pass
    assert time.monotonic() - started < 15  # and the hung process was cleaned up, not waited on forever


async def test_connection_lost_during_call_is_reported_and_cleanup_is_safe():
    started = time.monotonic()
    async with fake_client("echo_server.py") as client:
        with pytest.raises(ServerConnectionError, match="die"):
            await client.call_tool("die")
        assert not client.is_connected
        with pytest.raises(NotConnectedError):
            await client.call_tool("echo", {"text": "x"})
    assert time.monotonic() - started < 15  # leaving the block did not raise or hang


async def test_a_short_call_timeout_does_not_break_connecting():
    """call_timeout limits tool calls only. Starting a server takes far longer than 0.2 s (Python start-up and
    imports), so this fails if the call timeout leaks into the handshake or tool discovery."""
    async with fake_client("echo_server.py", call_timeout=0.2) as client:
        assert client.is_connected and {t.name for t in client.tools} >= {"echo", "shout"}
        assert (await client.call_tool("echo", {"text": "hi"})).data == {"echoed": "hi"}


async def test_tool_call_that_takes_too_long_raises_a_clear_timeout():
    started = time.monotonic()
    async with fake_client("slow_server.py", call_timeout=1) as client:
        with pytest.raises(ServerConnectionError, match=r"'slow' did not answer within 1s"):
            await client.call_tool("slow", {"seconds": 4})
        assert time.monotonic() - started < 6      # the caller was released at the timeout, not after the 4 s sleep
    assert time.monotonic() - started < 25         # and closing still stops the busy server


# ---------- cleanup ----------
def _alive(pid: int) -> bool:
    if sys.platform == "win32":          # os.kill(pid, 0) would TERMINATE the process on Windows
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        exit_code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return exit_code.value == 259    # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


async def test_server_process_is_stopped_when_client_closes(tmp_path):
    pid_file = tmp_path / "pid.txt"
    client = MCPClient(args=[str(FAKES / "echo_server.py")], env={"PID_FILE": str(pid_file)})
    async with client:
        pid = int(pid_file.read_text())
        assert _alive(pid)
    for _ in range(50):  # allow a moment for the OS to reap the process
        if not _alive(pid):
            break
        await asyncio.sleep(0.1)
    assert not _alive(pid), "server process was left running"


async def test_server_process_is_stopped_even_if_caller_code_fails(tmp_path):
    pid_file = tmp_path / "pid.txt"
    with pytest.raises(RuntimeError, match="boom"):
        async with MCPClient(args=[str(FAKES / "echo_server.py")], env={"PID_FILE": str(pid_file)}):
            pid = int(pid_file.read_text())
            raise RuntimeError("boom")
    for _ in range(50):
        if not _alive(pid):
            break
        await asyncio.sleep(0.1)
    assert not _alive(pid)


# ---------- command-line helpers ----------
async def test_parse_cli_arguments_uses_schema_types(db_path):
    async with inventory_client(db_path) as client:
        search = client.get_tool("search_products")
        assert parse_cli_arguments(search, ["query=mouse", "limit=3"]) == {"query": "mouse", "limit": 3}
        # a numeric-looking value stays text when the schema says string
        assert parse_cli_arguments(search, ["query=123"]) == {"query": "123"}
        stock = client.get_tool("check_stock")
        assert parse_cli_arguments(stock, ["product_id=7"]) == {"product_id": 7}
        assert parse_cli_arguments(stock, ["product_id=null"]) == {"product_id": None}
        assert parse_cli_arguments(stock, [], '{"product_id": 7}') == {"product_id": 7}
        with pytest.raises(InvalidToolArgumentsError):
            parse_cli_arguments(stock, ["product_id=abc"])
        with pytest.raises(InvalidToolArgumentsError):
            parse_cli_arguments(stock, ["no-equals-sign"])
        with pytest.raises(InvalidToolArgumentsError):
            parse_cli_arguments(stock, [], "{not json")
        with pytest.raises(InvalidToolArgumentsError):
            parse_cli_arguments(stock, [], "[1, 2]")


def run_cli(db_path, *args):
    env = {**os.environ, "DB_PATH": str(db_path)}
    return subprocess.run([sys.executable, "mcp_client.py", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=60)


def test_cli_list_and_call(db_path):
    listed = run_cli(db_path, "list")
    assert listed.returncode == 0 and "5 tool(s) discovered" in listed.stdout
    ok = run_cli(db_path, "call", "check_stock", "product_id=7")
    assert ok.returncode == 0 and "out_of_stock" in ok.stdout


def test_cli_exit_codes(db_path):
    assert run_cli(db_path, "call", "nope").returncode == 1                                   # invalid call
    assert run_cli(db_path, "call", "get_product_details", "product_id=9999").returncode == 2  # tool error
    assert run_cli(db_path, "--server", "/no/such.py", "list").returncode == 1                # connection failure
