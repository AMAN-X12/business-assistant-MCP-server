"""A tiny MCP server whose only tool takes a long time (used to test client call timeouts)."""
import time
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("slow-test-server")


@mcp.tool()
def slow(seconds: int = 5) -> str:
    """Sleep, then answer."""
    time.sleep(seconds)
    return "done"


if __name__ == "__main__":
    mcp.run()
