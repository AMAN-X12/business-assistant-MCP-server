"""Custom exceptions shared by every layer (database, services, MCP tools).

Having our own exception types lets the MCP server later turn each one into a
clear, friendly message for the LLM instead of a raw Python traceback.
"""


class InventoryError(Exception):
    """Base class for all errors raised by this project."""


class InvalidInputError(InventoryError):
    """The caller supplied a bad value (wrong type, empty text, out of range)."""


class ProductNotFoundError(InventoryError):
    """No product exists with the requested id."""


class DatabaseError(InventoryError):
    """A SQLite problem (missing file, locked DB, constraint violation...)."""


class ConfigError(InventoryError):
    """A required setting (for example the API key) is missing."""


class AmbiguousProductError(InventoryError):
    """A product name matched more than one product, so the caller must be more specific."""
