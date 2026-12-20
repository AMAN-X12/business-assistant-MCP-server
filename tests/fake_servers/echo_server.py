"""A tiny, unrelated MCP server. Proves the client discovers tools dynamically
(these tools do not exist in the inventory server). Writes its PID to $PID_FILE."""
import os
from mcp.server.fastmcp import FastMCP

if os.getenv("PID_FILE"):
    with open(os.environ["PID_FILE"], "w") as f:
        f.write(str(os.getpid()))

mcp = FastMCP("echo-test-server")


@mcp.tool()
def echo(text: str, times: int = 1) -> dict:
    """Repeat the text."""
    return {"echoed": " ".join([text] * times)}


@mcp.tool()
def shout(text: str) -> str:
    """Return the text in upper case."""
    return text.upper()


@mcp.tool()
def env_keys() -> list[str]:
    """Names of environment variables in this server process that look like secrets."""
    return sorted(k for k in os.environ if any(w in k.upper() for w in ("KEY", "SECRET", "TOKEN", "PASSWORD")))


@mcp.tool()
def die() -> str:
    """Kill the server process abruptly (used to test connection loss)."""
    os._exit(3)


if __name__ == "__main__":
    mcp.run()
