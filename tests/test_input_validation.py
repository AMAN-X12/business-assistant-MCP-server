"""Requirement 8: invalid inputs are handled properly - at every layer, for every tool.

Layer 1 (service functions, in-process) - bad values raise our own InvalidInputError / ProductNotFoundError.
Layer 2 (the MCP server, raw protocol)  - the same bad values come back as isError results, never a crash,
                                          never a traceback, never internal details.
Layer 3 (the MCP client)                - obviously wrong calls are refused before they are sent.
"""

import sqlite3

import pytest

from inventory_mcp.errors import InvalidInputError, InventoryError
from inventory_mcp.server.services import product_service, report_service, stock_service
from mcp_client import InvalidToolArgumentsError, MCPClient, UnknownToolError, result_text

LONG = "x" * 101

# ------------------------------------------------------------------------------------------------
# Layer 1: services
# ------------------------------------------------------------------------------------------------
SERVICE_CASES = [
    # (id, callable taking db_path)
    ("search: empty query", lambda db: product_service.search_products("", db_path=db)),
    ("search: blank query", lambda db: product_service.search_products("   ", db_path=db)),
    ("search: None query", lambda db: product_service.search_products(None, db_path=db)),
    ("search: number query", lambda db: product_service.search_products(5, db_path=db)),
    ("search: 101-char query", lambda db: product_service.search_products(LONG, db_path=db)),
    ("search: limit 0", lambda db: product_service.search_products("a", limit=0, db_path=db)),
    ("search: limit -1", lambda db: product_service.search_products("a", limit=-1, db_path=db)),
    ("search: limit 51", lambda db: product_service.search_products("a", limit=51, db_path=db)),
    ("search: limit text", lambda db: product_service.search_products("a", limit="5", db_path=db)),
    ("search: limit float", lambda db: product_service.search_products("a", limit=2.5, db_path=db)),
    ("search: limit bool", lambda db: product_service.search_products("a", limit=True, db_path=db)),
    ("search: blank category", lambda db: product_service.search_products("a", category=" ", db_path=db)),
    ("details: id 0", lambda db: product_service.get_product_details(0, db_path=db)),
    ("details: id -3", lambda db: product_service.get_product_details(-3, db_path=db)),
    ("details: id text", lambda db: product_service.get_product_details("abc", db_path=db)),
    ("details: id float", lambda db: product_service.get_product_details(1.5, db_path=db)),
    ("details: id None", lambda db: product_service.get_product_details(None, db_path=db)),
    ("details: id bool", lambda db: product_service.get_product_details(True, db_path=db)),
    ("stock: nothing given", lambda db: stock_service.check_stock(db_path=db)),
    ("stock: both given", lambda db: stock_service.check_stock(product_id=1, product_name="x", db_path=db)),
    ("stock: id 0", lambda db: stock_service.check_stock(product_id=0, db_path=db)),
    ("stock: blank name", lambda db: stock_service.check_stock(product_name="  ", db_path=db)),
    ("stock: 101-char name", lambda db: stock_service.check_stock(product_name=LONG, db_path=db)),
    ("sales: bad date format", lambda db: report_service.get_sales_summary(start_date="12/01/2026", db_path=db)),
    ("sales: impossible date", lambda db: report_service.get_sales_summary(start_date="2026-02-30", db_path=db)),
    ("sales: month 13", lambda db: report_service.get_sales_summary(end_date="2026-13-01", db_path=db)),
    ("sales: no separators", lambda db: report_service.get_sales_summary(start_date="20261201", db_path=db)),
    ("sales: number as date", lambda db: report_service.get_sales_summary(start_date=20261201, db_path=db)),
    ("sales: start after end", lambda db: report_service.get_sales_summary("2026-12-31", "2026-12-01", db_path=db)),
    ("sales: SQL in date", lambda db: report_service.get_sales_summary(start_date="2026-01-01' OR '1'='1", db_path=db)),
]


@pytest.mark.parametrize("label, call", SERVICE_CASES, ids=[c[0] for c in SERVICE_CASES])
def test_services_reject_invalid_input_with_our_own_errors(db_path, label, call):
    with pytest.raises(InventoryError) as info:
        call(db_path)
    assert str(info.value), "error message must not be empty"
    assert not isinstance(info.value, sqlite3.Error)


def test_service_error_messages_say_what_is_wrong(db_path):
    with pytest.raises(InvalidInputError, match="limit must be a whole number between 1 and 50"):
        product_service.search_products("a", limit=99, db_path=db_path)
    with pytest.raises(InvalidInputError, match="YYYY-MM-DD"):
        report_service.get_sales_summary(start_date="tomorrow", db_path=db_path)
    with pytest.raises(InvalidInputError, match="exactly one of product_id or product_name"):
        stock_service.check_stock(db_path=db_path)


# ------------------------------------------------------------------------------------------------
# Layer 2: the real MCP server
# ------------------------------------------------------------------------------------------------
SERVER_MUST_REJECT = [
    ("search_products", {}),
    ("search_products", {"query": ""}),
    ("search_products", {"query": "   "}),
    ("search_products", {"query": None}),
    ("search_products", {"query": 5}),
    ("search_products", {"query": ["mouse"]}),
    ("search_products", {"query": LONG}),
    ("search_products", {"query": "a", "limit": 0}),
    ("search_products", {"query": "a", "limit": -5}),
    ("search_products", {"query": "a", "limit": 51}),
    ("search_products", {"query": "a", "limit": "many"}),
    ("search_products", {"query": "a", "limit": 2.5}),
    ("search_products", {"query": "a", "limit": True}),        # regression: used to be silently treated as 1
    ("search_products", {"query": "a", "limit": None}),
    ("search_products", {"query": "a", "category": ""}),
    ("get_product_details", {}),
    ("get_product_details", {"product_id": 0}),
    ("get_product_details", {"product_id": -1}),
    ("get_product_details", {"product_id": 1.5}),
    ("get_product_details", {"product_id": "abc"}),
    ("get_product_details", {"product_id": None}),
    ("get_product_details", {"product_id": True}),            # regression: used to return product 1
    ("get_product_details", {"product_id": [1]}),
    ("get_product_details", {"product_id": 9999}),
    ("get_product_details", {"product_id": 10 ** 20}),
    ("check_stock", {}),
    ("check_stock", {"product_id": 1, "product_name": "Google Pixel 8"}),
    ("check_stock", {"product_id": 0}),
    ("check_stock", {"product_id": True}),
    ("check_stock", {"product_id": "x"}),
    ("check_stock", {"product_id": 9999}),
    ("check_stock", {"product_name": ""}),
    ("check_stock", {"product_name": LONG}),
    ("check_stock", {"product_name": 5}),
    ("check_stock", {"product_name": "no such product"}),
    ("check_stock", {"product_name": "logitech"}),            # ambiguous
    ("check_stock", {"product_name": "x'; DROP TABLE products; --"}),
    ("get_sales_summary", {"start_date": "12/01/2026"}),
    ("get_sales_summary", {"start_date": "2026-1-5"}),
    ("get_sales_summary", {"start_date": "2026-02-30"}),
    ("get_sales_summary", {"start_date": "2026-13-01"}),
    ("get_sales_summary", {"start_date": " 2026-12-01"}),
    ("get_sales_summary", {"start_date": "٢٠٢٦-12-01"}),      # non-ASCII digits
    ("get_sales_summary", {"start_date": 20261201}),
    ("get_sales_summary", {"end_date": "yesterday"}),
    ("get_sales_summary", {"start_date": "2026-12-31", "end_date": "2026-12-01"}),
    ("get_sales_summary", {"start_date": "2026-01-01' OR '1'='1"}),
    ("no_such_tool", {}),
]

SERVER_MUST_ACCEPT = [
    ("search_products", {"query": "  mouse  "}),               # surrounding spaces are trimmed
    ("search_products", {"query": "MOUSE", "category": "ACCESSORIES"}),
    ("search_products", {"query": "x" * 100}),                 # exactly at the limit
    ("search_products", {"query": "a", "limit": 1}),
    ("search_products", {"query": "a", "limit": 50}),
    ("search_products", {"query": "café ☕"}),                  # unicode is fine (no match, no error)
    ("search_products", {"query": "\U0001F4BB"}),
    ("search_products", {"query": "%"}),                       # wildcard characters are plain text
    ("search_products", {"query": "_"}),
    ("search_products", {"query": "'; DROP TABLE products; --"}),
    ("search_products", {"query": "mou\x00se"}),
    ("get_product_details", {"product_id": 1}),
    ("get_product_details", {"product_id": "7"}),              # numeric text is converted
    ("get_product_details", {"product_id": 7.0}),              # whole floats are converted
    ("check_stock", {"product_id": 7}),
    ("check_stock", {"product_name": "GOOGLE PIXEL 8"}),
    ("check_stock", {"product_id": None, "product_name": "Google Pixel 8"}),
    ("get_low_stock_products", {}),
    ("get_sales_summary", {}),
    ("get_sales_summary", {"start_date": "2026-12-01", "end_date": "2026-12-01"}),   # same day
    ("get_sales_summary", {"start_date": "2028-02-29"}),       # real leap day
    ("get_sales_summary", {"start_date": "1900-01-01", "end_date": "2999-12-31"}),
]


async def test_server_rejects_every_invalid_input_cleanly(db_path):
    leaked_or_accepted = []
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        for tool, args in SERVER_MUST_REJECT:
            result = await client.session.call_tool(tool, args)
            text = result_text(result)
            if not result.isError:
                leaked_or_accepted.append((tool, args, "was ACCEPTED"))
            elif not text.strip():
                leaked_or_accepted.append((tool, args, "empty error message"))
            elif any(bad in text for bad in ("Traceback", "sqlite", ".db", str(db_path.parent))):
                leaked_or_accepted.append((tool, args, f"leaked internals: {text[:120]}"))
        assert client.is_connected, "the server died while handling invalid input"
    assert not leaked_or_accepted, "\n".join(map(str, leaked_or_accepted))


async def test_server_accepts_valid_but_unusual_inputs(db_path):
    wrongly_rejected = []
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        for tool, args in SERVER_MUST_ACCEPT:
            result = await client.session.call_tool(tool, args)
            if result.isError:
                wrongly_rejected.append((tool, args, result_text(result)[:150]))
    assert not wrongly_rejected, "\n".join(map(str, wrongly_rejected))


async def test_injection_attempts_change_nothing(db_path):
    def counts():
        with sqlite3.connect(db_path) as conn:
            return (conn.execute("SELECT COUNT(*) FROM products").fetchone()[0], conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0])

    before = counts()
    evil = ["'; DROP TABLE products; --", '" OR 1=1 --', "1; DELETE FROM sales", "%' UNION SELECT * FROM sales --"]
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        for text in evil:
            assert (await client.session.call_tool("search_products", {"query": text})).structuredContent["count"] == 0
            assert (await client.session.call_tool("check_stock", {"product_name": text})).isError
            assert (await client.session.call_tool("get_sales_summary", {"start_date": text})).isError
        assert (await client.session.call_tool("search_products", {"query": "mouse"})).structuredContent["count"] == 2
    assert counts() == before == (30, 150)


async def test_server_keeps_working_after_a_burst_of_bad_requests(db_path):
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        for _ in range(15):
            assert (await client.session.call_tool("get_product_details", {"product_id": -1})).isError
        good = await client.call_tool("get_product_details", {"product_id": 1})
    assert not good.is_error and good.data["product_name"] == "Dell XPS 13 Laptop"


# ------------------------------------------------------------------------------------------------
# Layer 3: the client refuses malformed calls before sending them
# ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("tool, args, error", [
    ("get_product_details", {}, InvalidToolArgumentsError),                       # missing required
    ("get_product_details", {"product_id": "7"}, InvalidToolArgumentsError),      # wrong type
    ("get_product_details", {"product_id": True}, InvalidToolArgumentsError),     # bool is not an integer
    ("get_product_details", {"product_id": 1, "colour": "red"}, InvalidToolArgumentsError),   # unknown argument
    ("search_products", {"query": 5}, InvalidToolArgumentsError),
    ("get_sales_summary", {"start_date": 20261201}, InvalidToolArgumentsError),
    ("search_product", {"query": "x"}, UnknownToolError),                         # misspelled tool
])
async def test_client_refuses_invalid_calls_without_contacting_the_server(db_path, tool, args, error):
    async with MCPClient(env={"DB_PATH": str(db_path)}) as client:
        with pytest.raises(error):
            await client.call_tool(tool, args)
        assert client.is_connected
