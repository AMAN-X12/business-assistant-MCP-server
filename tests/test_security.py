"""Secrets handling: the Gemini API key must stay inside the assistant process and out of all output.

Least-privilege design under test:
  * agent.py reads GEMINI_API_KEY (the only place that needs it);
  * the MCP server process must NOT receive it - neither from the parent's environment (the MCP SDK starts
    servers with a trimmed environment) nor from the .env file (inventory_mcp/config.py loads only an allow-list).
"""

import os

import pytest

import agent
from inventory_mcp import config
from mcp_client import MCPClient
from tests.test_agent import ScriptedLLM, call
from tests.test_agent_cli import args, patch_gemini, stock_answer

FAKES = os.path.join(os.path.dirname(__file__), "fake_servers")
SECRET = "SUPER-SECRET-KEY-VALUE-123"


def loaded():
    """What the loader put into the environment (pytest itself adds PYTEST_CURRENT_TEST while a test runs)."""
    return {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}


# ---------- the server's .env loader ----------
@pytest.fixture
def clean_environ(monkeypatch):
    """Replace os.environ with an empty dict for the test, so nothing leaks in or out."""
    monkeypatch.setattr(os, "environ", {})


def test_server_env_loader_reads_only_its_allow_listed_keys(tmp_path, clean_environ):
    env_file = tmp_path / ".env"
    env_file.write_text(f"DB_PATH=/data/x.db\nLOG_LEVEL=INFO\nGEMINI_API_KEY={SECRET}\nGOOGLE_API_KEY={SECRET}\nOTHER=1\n")
    config.load_server_env(env_file)
    assert loaded() == {"DB_PATH": "/data/x.db", "LOG_LEVEL": "INFO"}
    assert SECRET not in "".join(os.environ.values())


def test_real_environment_variables_win_over_the_env_file(tmp_path, clean_environ):
    os.environ["DB_PATH"] = "/from/shell.db"
    env_file = tmp_path / ".env"
    env_file.write_text("DB_PATH=/from/file.db\n")
    config.load_server_env(env_file)
    assert os.environ["DB_PATH"] == "/from/shell.db"


def test_missing_or_empty_env_file_is_fine(tmp_path, clean_environ):
    config.load_server_env(tmp_path / "does-not-exist")
    (tmp_path / ".env").write_text("")
    config.load_server_env(tmp_path / ".env")
    assert loaded() == {}


def test_the_test_run_is_isolated_from_the_developers_own_settings():
    """A real key / log level in the developer's .env must not influence tests or reach the real API."""
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_MODEL", "GEMINI_TEMPERATURE"):
        assert name not in os.environ
    assert os.environ["LOG_LEVEL"] == "WARNING"
    assert "default_test.db" in os.environ["DB_PATH"]


def test_allow_list_is_only_what_the_server_needs():
    assert set(config.SERVER_ENV_KEYS) == {"DB_PATH", "LOG_LEVEL"}


# ---------- the server process ----------
async def test_server_process_does_not_inherit_secrets_from_the_parent_environment(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    monkeypatch.setenv("GOOGLE_API_KEY", SECRET)
    monkeypatch.setenv("MY_SERVICE_PASSWORD", SECRET)
    async with MCPClient(args=[os.path.join(FAKES, "echo_server.py")]) as client:
        visible = (await client.call_tool("env_keys")).data["result"]
    assert not {"GEMINI_API_KEY", "GOOGLE_API_KEY", "MY_SERVICE_PASSWORD"} & set(visible)


def test_forward_env_passes_only_the_named_variables(monkeypatch):
    from mcp_client import forward_env
    monkeypatch.setenv("DB_PATH", "/x.db")
    monkeypatch.setenv("GEMINI_API_KEY", SECRET)
    monkeypatch.delenv("LOG_LEVEL", raising=False)       # the suite pins it to WARNING; this test needs it unset
    assert forward_env("DB_PATH", "LOG_LEVEL") == {"DB_PATH": "/x.db"}
    monkeypatch.delenv("DB_PATH")
    assert forward_env("DB_PATH") is None


# ---------- the key never appears in anything the assistant prints ----------
async def test_api_key_never_appears_in_output_or_verbose_logs(monkeypatch, capsys):
    created = patch_gemini(monkeypatch, ScriptedLLM(call(("check_stock", {"product_id": 7})), stock_answer))
    monkeypatch.setattr(agent, "get_api_key", lambda: SECRET)
    code = await agent.run(args(question=["stock of 7?"], verbose=True))
    captured = capsys.readouterr()
    assert code == 0 and created["api_key"] == SECRET        # the key did reach the (fake) backend...
    assert SECRET not in captured.out and SECRET not in captured.err   # ...and nowhere else


def test_placeholder_key_from_the_example_file_is_never_used(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "your-key-here")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(agent.AgentConfigError):
        agent.get_api_key()


def test_env_example_contains_no_real_secret_and_env_files_are_git_ignored():
    root = os.path.dirname(os.path.dirname(__file__))
    example = open(os.path.join(root, ".env.example"), encoding="utf-8").read()
    assert "GEMINI_API_KEY=your-key-here" in example
    ignored = open(os.path.join(root, ".gitignore"), encoding="utf-8").read().split()
    assert ".env" in ignored and ".env.*" in ignored and "!.env.example" in ignored
