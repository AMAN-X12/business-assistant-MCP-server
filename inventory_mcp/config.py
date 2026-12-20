"""Central settings for the SERVER side, read from environment variables and the .env file.

Least privilege: the MCP server process only needs to know where the database is and how
verbose to log. It therefore loads ONLY those keys from `.env`. Secrets that belong to the
assistant (for example GEMINI_API_KEY) never enter the server process.
"""

import os
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = "data/inventory.db"
SERVER_ENV_KEYS = ("DB_PATH", "LOG_LEVEL")  # the only .env settings the server may read


def load_server_env(env_file: Path | None = None) -> None:
    """Copy the allowed keys from .env into os.environ. Real environment variables win."""
    env_file = env_file or PROJECT_ROOT / ".env"
    if not env_file.is_file():
        return
    for key, value in dotenv_values(env_file).items():
        if key in SERVER_ENV_KEYS and value is not None and key not in os.environ:
            os.environ[key] = value


load_server_env()


def get_db_path() -> Path:
    """Return the SQLite file path. Relative paths are relative to the project root."""
    path = Path(os.getenv("DB_PATH", DEFAULT_DB_PATH))
    return path if path.is_absolute() else PROJECT_ROOT / path
