"""Product search and detail logic. No MCP code here."""

from pathlib import Path

from inventory_mcp.database import queries
from inventory_mcp.database.connection import get_connection
from inventory_mcp.server.schemas import ProductDetails, ProductSummary, SearchProductsResult
from inventory_mcp.server.services.stock_service import stock_status
from inventory_mcp.validation import optional_text, require_in_range, require_text


def search_products(query: str, category: str | None = None, limit: int = 10,
                    db_path: str | Path | None = None) -> SearchProductsResult:
    query = require_text(query, "query")
    category = optional_text(category, "category")
    limit = require_in_range(limit, "limit", 1, 50)
    with get_connection(db_path, read_only=True) as conn:
        rows = queries.search_products(conn, query, category, limit)
        total = queries.count_search_matches(conn, query, category)
    products = [ProductSummary.model_validate(r) for r in rows]
    return SearchProductsResult(query=query, category_filter=category, limit=limit, count=len(products),
                                total_matches=total, truncated=total > len(products), products=products)


def get_product_details(product_id: int, db_path: str | Path | None = None) -> ProductDetails:
    with get_connection(db_path, read_only=True) as conn:
        product = queries.get_product_by_id(conn, product_id)  # raises ProductNotFoundError
        stats = queries.get_product_sales_stats(conn, product_id)
    return ProductDetails(
        **product,
        stock_status=stock_status(product["stock_quantity"], product["low_stock_threshold"]),
        **stats,
    )
