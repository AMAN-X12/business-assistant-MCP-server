"""Reusable SQLite connection and query helpers.

Typical use:

    with get_connection(read_only=True) as conn:
        rows = fetch_all(conn, "SELECT * FROM products WHERE category = ?", ("Audio",))

Rules followed here:
  * Foreign keys are switched ON (SQLite leaves them off by default).
  * Rows come back as plain dicts.
  * Values are ALWAYS passed as `?` parameters, never pasted into SQL text
    (this prevents SQL injection).
  * Any sqlite3 error is converted to our DatabaseError.
"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence

from inventory_mcp.config import get_db_path
from inventory_mcp.errors import DatabaseError


@contextmanager
def get_connection(db_path: str | Path | None = None, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
    """Open a connection; commit on success, roll back on error, always close.

    read_only=True opens the file in SQLite read-only mode, so even a bug
    cannot modify data. The MCP query tools will use this.
    """
    path = Path(db_path) if db_path else get_db_path()

    if read_only:
        if not path.exists():
            raise DatabaseError(f"Database file not found: {path}. Run: python scripts/seed_db.py")
        target, use_uri = f"{path.resolve().as_uri()}?mode=ro", True
    else:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DatabaseError(f"Cannot create database folder {path.parent}: {exc}") from exc
        target, use_uri = str(path), False

    try:
        conn = sqlite3.connect(target, uri=use_uri, timeout=10)
    except sqlite3.Error as exc:
        raise DatabaseError(f"Cannot open database {path}: {exc}") from exc

    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        if not read_only:
            conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        raise DatabaseError(f"Database error: {exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def fetch_all(conn: sqlite3.Connection, sql: str, params: Sequence = ()) -> list[dict]:
    """Run a SELECT and return every row as a dict."""
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    except sqlite3.Error as exc:
        raise DatabaseError(f"Query failed: {exc}") from exc


def fetch_one(conn: sqlite3.Connection, sql: str, params: Sequence = ()) -> dict | None:
    """Run a SELECT and return the first row as a dict, or None."""
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.Error as exc:
        raise DatabaseError(f"Query failed: {exc}") from exc
    return dict(row) if row else None


def execute(conn: sqlite3.Connection, sql: str, params: Sequence = ()) -> int:
    """Run an INSERT/UPDATE/DELETE. Returns the last inserted row id."""
    try:
        return conn.execute(sql, params).lastrowid
    except sqlite3.Error as exc:
        raise DatabaseError(f"Statement failed: {exc}") from exc
