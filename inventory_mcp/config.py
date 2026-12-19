"""Central settings, read from environment variables / the .env file.

Nothing secret is stored in code. Values are read when a function is called
(not at import time) so tests can override them easily.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")  # silently does nothing if .env is missing

DEFAULT_DB_PATH = "data/inventory.db"


def get_db_path() -> Path:
    """Return the SQLite file path. Relative paths are relative to the project root."""
    path = Path(os.getenv("DB_PATH", DEFAULT_DB_PATH))
    return path if path.is_absolute() else PROJECT_ROOT / path
