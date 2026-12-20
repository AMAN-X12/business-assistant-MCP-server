"""Integration tests: start the REAL server (mcp_server.py) over stdio and use a real MCP client."""

import pytest

from contextlib import asynccontextmanager

from mcp_client import MCPClient, result_text

EXPECTED_TOOLS = {"search_products", "get_product_details", "check_stock", "get_low_stock_products", "get_sales_summary"}


@asynccontextmanager
async def session_for(db_path):
    """Raw SDK session to a server that uses the temporary test database.

    These tests deliberately bypass the client's own argument checks (MCPClient.call_tool)
    so that the SERVER's validation and error handling are what is being tested.
    """
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        yield client.session


# ---------- discovery ----------
async def test_tool_discovery(db_path):
    async with session_for(db_path) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
    assert set(tools) == EXPECTED_TOOLS
    for tool in tools.values():
        assert tool.description and len(tool.description) > 40       # meaningful description
        assert tool.inputSchema["type"] == "object"
        assert tool.outputSchema is not None                         # structured output declared
        assert tool.annotations.readOnlyHint is True


async def test_input_schemas_describe_parameters(db_path):
    async with session_for(db_path) as session:
        tools = {t.name: t for t in (await session.list_tools()).tools}
    search = tools["search_products"].inputSchema
    assert search["required"] == ["query"]
    assert search["properties"]["limit"]["minimum"] == 1 and search["properties"]["limit"]["maximum"] == 50
    assert all("description" in spec for spec in search["properties"].values())
    assert tools["get_product_details"].inputSchema["required"] == ["product_id"]
    # results tell the model when a list is partial
    assert {"total_matches", "truncated"} <= set(tools["search_products"].outputSchema["properties"])
    assert {"total_low_stock", "truncated"} <= set(tools["get_low_stock_products"].outputSchema["properties"])
    assert "truncated" in tools["search_products"].description and "partial" in tools["search_products"].description
    assert tools["get_low_stock_products"].inputSchema["properties"] == {}


async def test_server_identifies_itself_after_the_handshake(db_path):
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        assert (client.server_name, client.is_connected) == ("inventory-assistant", True)


# ---------- successful calls ----------
async def test_search_products_call(db_path):
    async with session_for(db_path) as session:
        r = await session.call_tool("search_products", {"query": "mouse"})
        empty = await session.call_tool("search_products", {"query": "zzz"})
    assert not r.isError
    assert r.structuredContent["count"] == 2
    assert {p["product_name"] for p in r.structuredContent["products"]} == {"Logitech M185 Wireless Mouse", "Logitech MX Master 3S Mouse"}
    assert not empty.isError and empty.structuredContent["count"] == 0


async def test_get_product_details_call(db_path):
    async with session_for(db_path) as session:
        r = await session.call_tool("get_product_details", {"product_id": 1})
    d = r.structuredContent
    assert d["product_name"] == "Dell XPS 13 Laptop" and d["price"] == 1199.99
    assert d["stock_status"] == "in_stock" and d["low_stock_threshold"] == 5


async def test_check_stock_calls(db_path):
    async with session_for(db_path) as session:
        by_id = await session.call_tool("check_stock", {"product_id": 7})
        by_name = await session.call_tool("check_stock", {"product_name": "Dell XPS 13 Laptop"})
    assert by_id.structuredContent["in_stock"] is False and by_id.structuredContent["stock_quantity"] == 0
    assert by_name.structuredContent["in_stock"] is True and by_name.structuredContent["stock_quantity"] == 14


async def test_get_low_stock_products_call(db_path):
    async with session_for(db_path) as session:
        r = await session.call_tool("get_low_stock_products", {})
    data = r.structuredContent
    assert data["count"] == 9
    assert {"product_name", "stock_quantity", "low_stock_threshold"} <= set(data["products"][0])


async def test_get_sales_summary_calls(db_path):
    async with session_for(db_path) as session:
        everything = await session.call_tool("get_sales_summary", {})
        nothing = await session.call_tool("get_sales_summary", {"start_date": "2000-01-01", "end_date": "2000-12-31"})
    s = everything.structuredContent
    assert s["total_transactions"] == 150 and s["total_units_sold"] == sum(p["units_sold"] for p in s["sales_by_product"])
    assert nothing.structuredContent["total_revenue"] == 0 and nothing.structuredContent["sales_by_product"] == []


# ---------- errors come back as isError results, not crashes ----------
@pytest.mark.parametrize("tool, args, fragment", [
    ("get_product_details", {"product_id": 9999}, "No product found"),
    ("get_product_details", {"product_id": 0}, "validation error"),
    ("get_product_details", {"product_id": "abc"}, "validation error"),
    ("get_product_details", {}, "validation error"),
    ("search_products", {"query": ""}, "validation error"),
    ("search_products", {"query": "x", "limit": 500}, "validation error"),
    ("check_stock", {}, "exactly one"),
    ("check_stock", {"product_id": 1, "product_name": "x"}, "exactly one"),
    ("check_stock", {"product_name": "logitech"}, "product_id"),
    ("check_stock", {"product_name": "unicorn"}, "No product found"),
    ("get_sales_summary", {"start_date": "12/01/2026"}, "validation error"),
    ("get_sales_summary", {"start_date": "2026-02-30"}, "real calendar date"),
    ("get_sales_summary", {"start_date": "2026-12-31", "end_date": "2026-12-01"}, "must not be later"),
    ("no_such_tool", {}, "Unknown tool"),
])
async def test_errors_are_reported_cleanly(db_path, tool, args, fragment):
    async with session_for(db_path) as session:
        r = await session.call_tool(tool, args)
        # the server must still be alive and usable after an error
        ok = await session.call_tool("get_low_stock_products", {})
    assert r.isError is True
    assert fragment in result_text(r)
    assert ok.isError is False


async def test_database_failure_does_not_leak_internal_details(tmp_path):
    missing = tmp_path / "secret-folder" / "missing.db"
    async with session_for(missing) as session:
        r = await session.call_tool("search_products", {"query": "mouse"})
    text = result_text(r)
    assert r.isError is True
    assert "database is currently unavailable" in text
    assert "secret-folder" not in text and "missing.db" not in text
