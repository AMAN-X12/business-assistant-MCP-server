"""Reusable read queries on products and sales.

Each function takes an open connection, validates its inputs, runs a
parameterized SQL query and returns plain dicts / lists of dicts.
The MCP services in later phases will call these functions.
"""

import sqlite3
from datetime import date, timedelta

from inventory_mcp.database.connection import fetch_all, fetch_one
from inventory_mcp.errors import ProductNotFoundError
from inventory_mcp.validation import (
    optional_text,
    require_in_range,
    require_non_negative_int,
    require_positive_int,
    require_text,
)

PRODUCT_COLUMNS = "product_id, product_name, category, description, price, stock_quantity, low_stock_threshold"


def _escape_like(text: str) -> str:
    """Make % and _ in user text match literally inside a LIKE pattern."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_products(conn: sqlite3.Connection, query: str, category: str | None = None, limit: int = 10) -> list[dict]:
    """Find products whose name, description or category contains `query` (case-insensitive)."""
    query = require_text(query, "query")
    category = optional_text(category, "category")
    limit = require_in_range(limit, "limit", 1, 50)

    pattern = f"%{_escape_like(query)}%"
    sql = (
        f"SELECT {PRODUCT_COLUMNS} FROM products "
        "WHERE (product_name LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\')"
    )
    params: list = [pattern, pattern, pattern]
    if category:
        sql += " AND category = ? COLLATE NOCASE"
        params.append(category)
    sql += " ORDER BY product_name LIMIT ?"
    params.append(limit)
    return fetch_all(conn, sql, params)


def get_product_by_id(conn: sqlite3.Connection, product_id: int) -> dict:
    """Return one product or raise ProductNotFoundError."""
    product_id = require_positive_int(product_id, "product_id")
    product = fetch_one(conn, f"SELECT {PRODUCT_COLUMNS} FROM products WHERE product_id = ?", (product_id,))
    if product is None:
        raise ProductNotFoundError(f"No product found with product_id {product_id}.")
    return product


def list_categories(conn: sqlite3.Connection) -> list[dict]:
    """Every category with its number of products."""
    return fetch_all(
        conn,
        "SELECT category, COUNT(*) AS product_count FROM products GROUP BY category ORDER BY category",
    )


def get_low_stock_products(conn: sqlite3.Connection, threshold: int | None = None, limit: int = 20) -> list[dict]:
    """Products at or below their own low_stock_threshold (or below `threshold` if given)."""
    limit = require_in_range(limit, "limit", 1, 100)
    if threshold is None:
        where, params = "stock_quantity <= low_stock_threshold", []
    else:
        where, params = "stock_quantity <= ?", [require_non_negative_int(threshold, "threshold")]
    sql = f"SELECT {PRODUCT_COLUMNS} FROM products WHERE {where} ORDER BY stock_quantity, product_name LIMIT ?"
    return fetch_all(conn, sql, params + [limit])


def get_sales_for_product(conn: sqlite3.Connection, product_id: int, limit: int = 20) -> list[dict]:
    """Most recent sales of one product. Raises ProductNotFoundError for unknown ids."""
    get_product_by_id(conn, product_id)  # validates id and checks existence
    limit = require_in_range(limit, "limit", 1, 100)
    return fetch_all(
        conn,
        "SELECT sale_id, product_id, quantity_sold, unit_price, total_amount, sale_date "
        "FROM sales WHERE product_id = ? ORDER BY sale_date DESC, sale_id DESC LIMIT ?",
        (product_id, limit),
    )


def get_sales_totals(conn: sqlite3.Connection, days: int = 30) -> dict:
    """Revenue, number of sales and units sold during the last `days` days."""
    days = require_in_range(days, "days", 1, 365)
    since = (date.today() - timedelta(days=days)).isoformat()
    row = fetch_one(
        conn,
        "SELECT COUNT(*) AS total_sales, COALESCE(SUM(quantity_sold), 0) AS units_sold, "
        "ROUND(COALESCE(SUM(total_amount), 0), 2) AS total_revenue FROM sales WHERE sale_date >= ?",
        (since,),
    )
    return {"period_days": days, "since": since, **row}
