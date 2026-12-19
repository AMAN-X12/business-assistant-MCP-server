"""Demo: an MCP client discovers the server's tools and calls every one of them.

Usage (project root):  python scripts/demo_client.py
(Run `python scripts/seed_db.py` first so the database exists.)
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from inventory_mcp.client.mcp_client import open_session, result_text  # noqa: E402


async def call(session, tool: str, arguments: dict, max_chars: int = 900) -> None:
    print(f"\n>>> {tool}({json.dumps(arguments)})")
    result = await session.call_tool(tool, arguments)
    if result.isError:
        print(f"    ERROR RESULT -> {result_text(result).splitlines()[0]}")
        return
    text = json.dumps(result.structuredContent, indent=2)
    print(text if len(text) <= max_chars else text[:max_chars] + "\n    ... (truncated)")


async def main() -> None:
    async with open_session() as session:
        tools = (await session.list_tools()).tools
        print("DISCOVERED TOOLS:", ", ".join(t.name for t in tools))

        print("\n===== 1. search_products =====")
        await call(session, "search_products", {"query": "mouse"})
        await call(session, "search_products", {"query": "a", "category": "Audio", "limit": 2})
        await call(session, "search_products", {"query": "no-such-product"})  # empty, not an error

        print("\n===== 2. get_product_details =====")
        await call(session, "get_product_details", {"product_id": 3})
        await call(session, "get_product_details", {"product_id": 9999})  # error: not found

        print("\n===== 3. check_stock =====")
        await call(session, "check_stock", {"product_id": 7})
        await call(session, "check_stock", {"product_name": "macbook"})
        await call(session, "check_stock", {"product_name": "logitech"})  # error: ambiguous
        await call(session, "check_stock", {})  # error: nothing provided

        print("\n===== 4. get_low_stock_products =====")
        await call(session, "get_low_stock_products", {}, max_chars=700)

        print("\n===== 5. get_sales_summary =====")
        await call(session, "get_sales_summary", {}, max_chars=700)
        await call(session, "get_sales_summary", {"start_date": "2026-12-01", "end_date": "2026-12-31"}, max_chars=500)
        await call(session, "get_sales_summary", {"start_date": "12/01/2026"})  # error: bad date


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:
        print(f"ERROR: could not talk to the MCP server: {exc}", file=sys.stderr)
        sys.exit(1)
