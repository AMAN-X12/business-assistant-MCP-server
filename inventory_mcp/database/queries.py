"""Reusable read queries on products and sales.

Each function takes an open connection, validates its inputs, runs a
parameterized SQL query and returns plain dicts / lists of dicts.
The MCP services in later phases will call these functions.
"""

import sqlite3
from datetime import date, timedelta

from inventory_mcp.database.connection import fetch_all, fetch_one
from inventory_mcp.errors import InvalidInputError, ProductNotFoundError
from inventory_mcp.validation import (
    optional_iso_date,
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


def _search_filter(query: str, category: str | None) -> tuple[str, list]:
    """WHERE clause (a constant string with `?` placeholders) and its parameters for a product search."""
    query = require_text(query, "query")
    category = optional_text(category, "category")
    pattern = f"%{_escape_like(query)}%"
    where = "(product_name LIKE ? ESCAPE '\\' OR category LIKE ? ESCAPE '\\')"
    params: list = [pattern, pattern]
    if category:
        where += " AND category = ? COLLATE NOCASE"
        params.append(category)
    return where, params


def search_products(conn: sqlite3.Connection, query: str, category: str | None = None, limit: int = 10) -> list[dict]:
    """Find products whose name or category contains `query` (case-insensitive, partial match)."""
    where, params = _search_filter(query, category)
    limit = require_in_range(limit, "limit", 1, 50)
    # nosec B608: `where` and PRODUCT_COLUMNS are constants of this module; every value is a bound parameter.
    sql = f"SELECT {PRODUCT_COLUMNS} FROM products WHERE {where} ORDER BY product_name LIMIT ?"  # nosec B608
    return fetch_all(conn, sql, [*params, limit])


def count_search_matches(conn: sqlite3.Connection, query: str, category: str | None = None) -> int:
    """How many products match, ignoring any limit (lets callers detect a truncated result)."""
    where, params = _search_filter(query, category)
    return fetch_one(conn, f"SELECT COUNT(*) AS n FROM products WHERE {where}", params)["n"]  # nosec B608


def get_product_by_id(conn: sqlite3.Connection, product_id: int) -> dict:
    """Return one product or raise ProductNotFoundError."""
    product_id = require_positive_int(product_id, "product_id")
    product = fetch_one(conn, f"SELECT {PRODUCT_COLUMNS} FROM products WHERE product_id = ?", (product_id,))  # nosec B608
    if product is None:
        raise ProductNotFoundError(f"No product found with product_id {product_id}.")
    return product


def list_categories(conn: sqlite3.Connection) -> list[dict]:
    """Every category with its number of products."""
    return fetch_all(
        conn,
        "SELECT category, COUNT(*) AS product_count FROM products GROUP BY category ORDER BY category",
    )


def _low_stock_filter(threshold: int | None) -> tuple[str, list]:
    if threshold is None:
        return "stock_quantity <= low_stock_threshold", []
    return "stock_quantity <= ?", [require_non_negative_int(threshold, "threshold")]


def get_low_stock_products(conn: sqlite3.Connection, threshold: int | None = None, limit: int = 20) -> list[dict]:
    """Products at or below their own low_stock_threshold (or below `threshold` if given)."""
    where, params = _low_stock_filter(threshold)
    limit = require_in_range(limit, "limit", 1, 100)
    sql = f"SELECT {PRODUCT_COLUMNS} FROM products WHERE {where} ORDER BY stock_quantity, product_name LIMIT ?"  # nosec B608
    return fetch_all(conn, sql, [*params, limit])


def count_low_stock_products(conn: sqlite3.Connection, threshold: int | None = None) -> int:
    """How many products are low on stock, ignoring any limit."""
    where, params = _low_stock_filter(threshold)
    return fetch_one(conn, f"SELECT COUNT(*) AS n FROM products WHERE {where}", params)["n"]  # nosec B608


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


def find_products_by_name(conn: sqlite3.Connection, name: str, limit: int = 10) -> list[dict]:
    """Look a product up by name. An exact (case-insensitive) match wins; otherwise partial matches."""
    name = require_text(name, "product_name")
    exact = fetch_all(
        conn,
        f"SELECT {PRODUCT_COLUMNS} FROM products WHERE product_name = ? COLLATE NOCASE LIMIT ?",  # nosec B608
        (name, limit),
    )
    if exact:
        return exact
    return fetch_all(
        conn,
        f"SELECT {PRODUCT_COLUMNS} FROM products WHERE product_name LIKE ? ESCAPE '\\' ORDER BY product_name LIMIT ?",  # nosec B608
        (f"%{_escape_like(name)}%", limit),
    )


def get_product_sales_stats(conn: sqlite3.Connection, product_id: int) -> dict:
    """All-time units sold, revenue and last sale date for one product."""
    return fetch_one(
        conn,
        "SELECT COALESCE(SUM(quantity_sold), 0) AS total_units_sold, "
        "ROUND(COALESCE(SUM(total_amount), 0), 2) AS total_revenue, "
        "MAX(sale_date) AS last_sale_date FROM sales WHERE product_id = ?",
        (product_id,),
    )


def _date_range(start_date: str | None, end_date: str | None) -> tuple[str | None, str | None]:
    start = optional_iso_date(start_date, "start_date")
    end = optional_iso_date(end_date, "end_date")
    if start and end and start > end:
        raise InvalidInputError("start_date must not be later than end_date.")
    return start, end


# `(? IS NULL OR sale_date >= ?)` lets one SQL statement handle "no filter" and "filter" safely.
_DATE_FILTER = "(? IS NULL OR s.sale_date >= ?) AND (? IS NULL OR s.sale_date <= ?)"


def get_sales_overview(conn: sqlite3.Connection, start_date: str | None = None, end_date: str | None = None) -> dict:
    """Totals for all sales, optionally limited to start_date..end_date (inclusive)."""
    start, end = _date_range(start_date, end_date)
    row = fetch_one(
        conn,
        "SELECT ROUND(COALESCE(SUM(s.total_amount), 0), 2) AS total_revenue, "
        "COALESCE(SUM(s.quantity_sold), 0) AS total_units_sold, "
        "COUNT(*) AS total_transactions, COUNT(DISTINCT s.product_id) AS products_sold "
        f"FROM sales s WHERE {_DATE_FILTER}",
        (start, start, end, end),
    )
    return {"start_date": start, "end_date": end, **row}


def get_sales_by_product(conn: sqlite3.Connection, start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Sales grouped by product, best revenue first."""
    start, end = _date_range(start_date, end_date)
    return fetch_all(
        conn,
        "SELECT p.product_id, p.product_name, p.category, SUM(s.quantity_sold) AS units_sold, "
        "ROUND(SUM(s.total_amount), 2) AS revenue, COUNT(*) AS transactions "
        "FROM sales s JOIN products p ON p.product_id = s.product_id "
        f"WHERE {_DATE_FILTER} GROUP BY p.product_id ORDER BY revenue DESC, p.product_name",
        (start, start, end, end),
    )
