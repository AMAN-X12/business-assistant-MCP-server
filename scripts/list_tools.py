"""Start the MCP server and print the tools it advertises (tool discovery).

Usage (project root):  python scripts/list_tools.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from inventory_mcp.client.mcp_client import open_session  # noqa: E402


async def main() -> None:
    async with open_session() as session:
        tools = (await session.list_tools()).tools
        print(f"Server exposes {len(tools)} tools:\n")
        for tool in tools:
            props = tool.inputSchema.get("properties", {})
            required = set(tool.inputSchema.get("required", []))
            print(f"* {tool.name}")
            first_paragraph = (tool.description or '').strip().split('\n\n')[0]
            print('    ' + ' '.join(first_paragraph.split()))
            for name, spec in props.items():
                kind = spec.get("type") or "/".join(t.get("type", "?") for t in spec.get("anyOf", []))
                print(f"    - {name} ({kind}, {'required' if name in required else 'optional'})")
            if not props:
                print("    (no parameters)")
            print()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception as exc:  # e.g. server failed to start
        print(f"ERROR: could not talk to the MCP server: {exc}", file=sys.stderr)
        sys.exit(1)
