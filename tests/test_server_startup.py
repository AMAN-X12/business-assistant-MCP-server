"""Requirement 1: the MCP server starts successfully (checked over the raw protocol, no client library).

Also: clean shutdown, stdout purity (stdout is the protocol channel), read-only behaviour and no leaking
of internal details. The server is started exactly as a real client would: `python mcp_server.py`.
"""

import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from mcp_client import MCPClient, result_text
from tests.conftest import coverage_env

ROOT = Path(__file__).resolve().parent.parent

INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "pytest-raw", "version": "0"}}}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
EXPECTED_TOOLS = {"search_products", "get_product_details", "check_stock", "get_low_stock_products", "get_sales_summary"}


def run_server(db_path, *requests, timeout=30, extra_env=None):
    """Start mcp_server.py and talk raw JSON-RPC to it the way a real client does.

    Sends the handshake plus `requests`, WAITS until every request has been answered, then closes stdin
    (= the client disconnecting). Returns (exit code, stdout lines, stderr text).
    """
    basics = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT") if k in os.environ}   # Python needs SYSTEMROOT on Windows
    env = {**basics, "DB_PATH": str(db_path), "LOG_LEVEL": "WARNING", **coverage_env(), **(extra_env or {})}
    proc = subprocess.Popen([sys.executable, "mcp_server.py"], cwd=ROOT, env=env, text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    watchdog = threading.Timer(timeout, proc.kill)      # a hung server must fail the test, not freeze it
    watchdog.start()
    try:
        for message in (INITIALIZE, INITIALIZED, *requests):
            proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

        waiting_for = {1} | {r["id"] for r in requests if "id" in r}
        lines = []
        while waiting_for:
            line = proc.stdout.readline()
            assert line, f"server closed stdout before answering {sorted(waiting_for)}"
            lines.append(line.strip())
            waiting_for.discard(json.loads(line).get("id"))

        proc.stdin.close()                               # client disconnects
        exit_code = proc.wait(timeout=timeout)
        lines += [line.strip() for line in proc.stdout.read().splitlines() if line.strip()]
        return exit_code, lines, proc.stderr.read()
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
        proc.stdout.close()
        proc.stderr.close()


def by_id(lines):
    return {msg["id"]: msg for msg in map(json.loads, lines) if "id" in msg}


def tool_call(request_id, name, arguments):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {"name": name, "arguments": arguments}}


def test_server_starts_and_completes_the_mcp_handshake(db_path):
    code, lines, stderr = run_server(db_path)
    reply = by_id(lines)[1]["result"]
    assert reply["serverInfo"]["name"] == "inventory-assistant"
    assert "tools" in reply["capabilities"]
    assert reply["protocolVersion"]
    assert "read-only" in reply["instructions"].lower()


def test_server_lists_its_tools_over_the_raw_protocol(db_path):
    _, lines, _ = run_server(db_path, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = by_id(lines)[2]["result"]["tools"]
    assert {t["name"] for t in tools} == EXPECTED_TOOLS
    assert all(t["inputSchema"]["type"] == "object" for t in tools)


def test_server_executes_a_tool_over_the_raw_protocol(db_path):
    _, lines, _ = run_server(db_path, tool_call(2, "check_stock", {"product_id": 7}))
    result = by_id(lines)[2]["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["product_name"] == "Google Pixel 8"
    assert result["structuredContent"]["stock_quantity"] == 0


def test_stdout_contains_only_protocol_messages(db_path):
    """A stray print() would corrupt the protocol channel. Every stdout line must be JSON-RPC."""
    _, lines, _ = run_server(db_path, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                             tool_call(3, "get_low_stock_products", {}), tool_call(4, "get_product_details", {"product_id": 9999}))
    assert len(lines) == 4                                  # exactly: 4 answers (initialize, list, 2 calls)
    for line in lines:
        message = json.loads(line)                          # raises if any line is not JSON
        assert message["jsonrpc"] == "2.0"


def test_server_shuts_down_cleanly_when_the_client_disconnects(db_path):
    code, _, stderr = run_server(db_path)                   # run_server closes stdin, like a client exiting
    assert code == 0
    assert "Traceback" not in stderr


def test_startup_is_quiet_and_error_free(db_path):
    _, _, stderr = run_server(db_path, tool_call(2, "get_low_stock_products", {}))
    assert "Traceback" not in stderr and "ERROR" not in stderr


def test_server_starts_without_a_database_and_reports_it_helpfully(tmp_path):
    missing = tmp_path / "does-not-exist.db"
    code, lines, stderr = run_server(missing, tool_call(2, "check_stock", {"product_id": 1}))
    replies = by_id(lines)
    assert replies[1]["result"]["serverInfo"]["name"] == "inventory-assistant"   # it still starts
    assert replies[2]["result"]["isError"] is True                                # tools fail politely
    assert "database is currently unavailable" in replies[2]["result"]["content"][0]["text"]
    assert "Database file not found" in stderr and "seed_db.py" in stderr          # operator gets the hint
    assert "Traceback" not in stderr and code == 0
    assert not missing.exists()                                                    # a read-only server never creates it


@pytest.mark.parametrize("level", ["verbose", "LOUD", "", "42", " info ", "debug"])
def test_server_starts_whatever_log_level_is_configured(db_path, level):
    """A typo in LOG_LEVEL (in .env or the shell) must never stop the server from starting."""
    code, lines, stderr = run_server(db_path, tool_call(2, "check_stock", {"product_id": 7}), extra_env={"LOG_LEVEL": level})
    replies = by_id(lines)
    assert replies[1]["result"]["serverInfo"]["name"] == "inventory-assistant"
    assert replies[2]["result"]["isError"] is False and code == 0
    assert "Traceback" not in stderr


def test_invalid_log_level_is_reported_on_stderr(db_path):
    _, _, stderr = run_server(db_path, extra_env={"LOG_LEVEL": "verbose"})
    assert "Ignoring invalid LOG_LEVEL 'VERBOSE'" in stderr


# ---------- in-process checks of the registered server object ----------
async def test_importing_the_server_registers_all_tools_as_read_only():
    import mcp_server
    tools = {t.name: t for t in await mcp_server.mcp.list_tools()}
    assert set(tools) == EXPECTED_TOOLS
    for tool in tools.values():
        assert tool.annotations.readOnlyHint is True and tool.annotations.destructiveHint is False


# ---------- guarantees about what the server does and does not do ----------
async def test_server_never_modifies_the_database(db_path):
    digest = lambda: hashlib.sha256(Path(db_path).read_bytes()).hexdigest()  # noqa: E731
    before = digest()
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        for name, args in [("search_products", {"query": "mouse"}), ("get_product_details", {"product_id": 1}),
                           ("check_stock", {"product_id": 1}), ("get_low_stock_products", {}), ("get_sales_summary", {}),
                           ("get_product_details", {"product_id": 9999}), ("search_products", {"query": "'; DROP TABLE products;--"})]:
            await client.call_tool(name, args)
    assert digest() == before


async def test_internal_details_never_leak_to_clients(tmp_path):
    from inventory_mcp.database.seed import initialize_database
    db = tmp_path / "secret-dir" / "inventory-secret.db"
    initialize_database(db)
    async with MCPClient(env={"DB_PATH": str(db)}) as client:
        outputs = []
        for name, args in [("search_products", {"query": "mouse"}), ("get_product_details", {"product_id": 9999}),
                           ("get_low_stock_products", {}), ("get_sales_summary", {})]:
            outputs.append(result_text(await client.session.call_tool(name, args)))
        db.unlink()                                          # now make the database vanish under the running server
        outputs.append(result_text(await client.session.call_tool("get_low_stock_products", {})))
    combined = "\n".join(outputs)
    assert "secret-dir" not in combined and "inventory-secret" not in combined and str(tmp_path) not in combined
    assert "sqlite" not in combined.lower() and "Traceback" not in combined


# ---------- the error-translation safety net (in-process, so every branch is reachable) ----------
def test_run_translates_known_errors_to_their_own_messages():
    import mcp_server
    from mcp.server.fastmcp.exceptions import ToolError
    from inventory_mcp.errors import AmbiguousProductError, InvalidInputError, ProductNotFoundError

    for exc in (InvalidInputError("bad value"), ProductNotFoundError("no such product"), AmbiguousProductError("which one?")):
        def raise_it(exc=exc):
            raise exc
        with pytest.raises(ToolError) as info:
            mcp_server._run(raise_it)
        assert str(info.value) == str(exc)


def test_run_hides_database_and_unexpected_error_details():
    import mcp_server
    from mcp.server.fastmcp.exceptions import ToolError
    from inventory_mcp.errors import DatabaseError

    def db_failure():
        raise DatabaseError("Cannot open database /srv/secret/prod.db: disk I/O error")

    def surprise():
        raise ZeroDivisionError("internal detail 1/0 at /srv/secret/code.py")

    with pytest.raises(ToolError, match="database is currently unavailable") as db_info:
        mcp_server._run(db_failure)
    with pytest.raises(ToolError, match="unexpected internal error") as other_info:
        mcp_server._run(surprise)
    for message in (str(db_info.value), str(other_info.value)):
        assert "secret" not in message and "disk I/O" not in message and "1/0" not in message
