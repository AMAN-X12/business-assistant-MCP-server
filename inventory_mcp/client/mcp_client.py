"""Minimal MCP client helper (official MCP Python SDK).

Starts mcp_server.py as a subprocess and connects over stdio.
Phase 5 will extend this for the LLM agent; for now it is used by the demo
scripts and by the tests.

    async with open_session() as session:
        tools = await session.list_tools()
        result = await session.call_tool("search_products", {"query": "mouse"})
"""

import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SERVER_SCRIPT = PROJECT_ROOT / "mcp_server.py"


@asynccontextmanager
async def open_session(env: dict[str, str] | None = None) -> AsyncIterator[ClientSession]:
    """Launch the server, perform the MCP handshake, and yield a ready ClientSession.

    `env` adds environment variables for the server process (e.g. DB_PATH for tests).
    The server is stopped automatically when the `async with` block ends.
    """
    params = StdioServerParameters(
        command=sys.executable,  # same Python (and virtual environment) as the client
        args=[str(SERVER_SCRIPT)],
        env=env,
        cwd=str(PROJECT_ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


def result_text(result: CallToolResult) -> str:
    """Join the text blocks of a tool result (used to read error messages)."""
    return "\n".join(block.text for block in result.content if getattr(block, "type", "") == "text")
