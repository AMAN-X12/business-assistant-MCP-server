"""Demonstration / smoke test of mcp_client.py against the real inventory server.

Shows: connection, dynamic tool discovery, successful tool execution, invalid calls,
and connection failure handling. Exits with code 0 only if every check passes.

Usage (project root):  python scripts/demo_client.py
(Run `python scripts/seed_db.py` first so the database exists.)
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mcp_client import (  # noqa: E402
    InvalidToolArgumentsError,
    MCPClient,
    MCPClientError,
    ServerConnectionError,
    UnknownToolError,
    format_result,
    format_tools,
    forward_env,
)

# Example arguments for tools we know how to demonstrate. This is demo data only:
# the client itself has no knowledge of any tool - it works with whatever the server advertises.
EXAMPLE_CALLS = {
    "search_products": {"query": "mouse"},
    "get_product_details": {"product_id": 3},
    "check_stock": {"product_name": "macbook"},
    "get_low_stock_products": {},
    "get_sales_summary": {"start_date": "2026-12-01"},
}

results: list[tuple[str, bool]] = []


def check(label: str, condition: bool) -> None:
    results.append((label, condition))
    print(f"  [{'PASS' if condition else 'FAIL'}] {label}")


async def main() -> None:
    print("1) CONNECT")
    async with MCPClient(env=forward_env("DB_PATH")) as client:
        check(f"connected to '{client.server_name}' v{client.server_version}", client.is_connected)

        print("\n2) DISCOVER TOOLS (from the server, nothing hard-coded)\n")
        print(format_tools(client.tools))
        check("server advertised at least one tool", len(client.tools) > 0)

        print("\n3) EXECUTE TOOLS")
        discovered = {t.name for t in client.tools}
        for name, arguments in EXAMPLE_CALLS.items():
            if name not in discovered:
                print(f"\n  (skipping {name}: not offered by this server)")
                continue
            print(f"\n>>> {name}({arguments})")
            result = await client.call_tool(name, arguments)
            print(format_result(result, max_rows=5))
            check(f"{name} succeeded", not result.is_error)

        print("\n4) INVALID CALLS")
        for label, coro_args, expected in [
            ("unknown tool name", ("check_stok", {"product_id": 1}), UnknownToolError),
            ("missing required argument", ("get_product_details", {}), InvalidToolArgumentsError),
            ("wrong argument type", ("get_product_details", {"product_id": "three"}), InvalidToolArgumentsError),
            ("unknown argument", ("get_product_details", {"product_id": 1, "colour": "red"}), InvalidToolArgumentsError),
        ]:
            try:
                await client.call_tool(*coro_args)
                check(f"{label} -> rejected", False)
            except expected as exc:
                print(f"  {type(exc).__name__}: {exc}")
                check(f"{label} -> rejected by client ({expected.__name__})", True)

        print("\n  Server-side error (valid call, but product does not exist):")
        result = await client.call_tool("get_product_details", {"product_id": 9999})
        print("  " + format_result(result))
        check("nonexistent product -> error result, connection still usable", result.is_error and client.is_connected)

    check("connection closed after the `async with` block", not client.is_connected)

    print("\n5) CONNECTION FAILURE")
    try:
        async with MCPClient(args=["/no/such/server.py"]):
            check("missing server script -> error", False)
    except ServerConnectionError as exc:
        print(f"  ServerConnectionError: {exc}")
        check("missing server script -> ServerConnectionError", True)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except MCPClientError as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    failed = [label for label, ok in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
    sys.exit(1 if failed else 0)
