"""Small, reusable input checks.

Every function either returns a cleaned value or raises InvalidInputError with a
message that is safe to show to a user (or an LLM).
"""

import re
from datetime import date

from inventory_mcp.errors import InvalidInputError


def _is_int(value) -> bool:
    # bool is a subclass of int in Python (True == 1), so reject it explicitly.
    return isinstance(value, int) and not isinstance(value, bool)


def require_positive_int(value, name: str) -> int:
    if not _is_int(value) or value <= 0:
        raise InvalidInputError(f"{name} must be a positive whole number (got {value!r}).")
    return value


def require_non_negative_int(value, name: str) -> int:
    if not _is_int(value) or value < 0:
        raise InvalidInputError(f"{name} must be zero or a positive whole number (got {value!r}).")
    return value


def require_text(value, name: str, max_length: int = 100) -> str:
    """Non-empty string, stripped of surrounding spaces."""
    if not isinstance(value, str) or not value.strip():
        raise InvalidInputError(f"{name} must be a non-empty text value.")
    value = value.strip()
    if len(value) > max_length:
        raise InvalidInputError(f"{name} must be at most {max_length} characters long.")
    return value


def optional_text(value, name: str, max_length: int = 100) -> str | None:
    """Like require_text, but None is allowed."""
    return None if value is None else require_text(value, name, max_length)


def require_in_range(value, name: str, minimum: int, maximum: int) -> int:
    if not _is_int(value) or not (minimum <= value <= maximum):
        raise InvalidInputError(f"{name} must be a whole number between {minimum} and {maximum} (got {value!r}).")
    return value


def require_iso_date(value, name: str) -> str:
    """Accept only real calendar dates written as YYYY-MM-DD (e.g. 2026-12-01)."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value.strip()):
        raise InvalidInputError(f"{name} must be a date in YYYY-MM-DD format (got {value!r}).")
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise InvalidInputError(f"{name} is not a real calendar date (got {value!r}).") from None


def optional_iso_date(value, name: str) -> str | None:
    return None if value is None else require_iso_date(value, name)
