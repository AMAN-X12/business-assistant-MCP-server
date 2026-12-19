"""Sales reporting logic. No MCP code here."""

from pathlib import Path

from inventory_mcp.database import queries
from inventory_mcp.database.connection import get_connection
from inventory_mcp.server.schemas import ProductSales, SalesSummary


def get_sales_summary(start_date: str | None = None, end_date: str | None = None,
                      db_path: str | Path | None = None) -> SalesSummary:
    with get_connection(db_path, read_only=True) as conn:
        overview = queries.get_sales_overview(conn, start_date, end_date)
        by_product = queries.get_sales_by_product(conn, start_date, end_date)
    return SalesSummary(**overview, sales_by_product=[ProductSales.model_validate(r) for r in by_product])
