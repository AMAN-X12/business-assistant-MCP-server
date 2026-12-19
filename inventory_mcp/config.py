"""Central settings, read from environment variables / the .env file.

Nothing secret is stored in code. Values are read when a function is called
(not at import time) so tests can override them easily.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

from inventory_mcp.errors import ConfigError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")  # silently does nothing if .env is missing

DEFAULT_DB_PATH = "data/inventory.db"


def get_db_path() -> Path:
    """Return the SQLite file path. Relative paths are relative to the project root."""
    path = Path(os.getenv("DB_PATH", DEFAULT_DB_PATH))
    return path if path.is_absolute() else PROJECT_ROOT / path


def get_llm_model() -> str:
    """Return the LLM model name from .env (needed from Phase 6)."""
    model = os.getenv("LLM_MODEL", "").strip()
    if not model:
        raise ConfigError("LLM_MODEL is not set. Copy .env.example to .env and fill it in.")
    return model


def get_api_key() -> str:
    """Return the LLM API key from the environment (needed from Phase 6)."""
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key or key == "your-key-here":
        raise ConfigError("ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add your key.")
    return key
