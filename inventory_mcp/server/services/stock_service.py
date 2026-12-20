"""Stock logic: single-product stock check and low-stock list. No MCP code here."""

from pathlib import Path

from inventory_mcp.database import queries
from inventory_mcp.database.connection import get_connection
from inventory_mcp.errors import AmbiguousProductError, InvalidInputError, ProductNotFoundError
from inventory_mcp.server.schemas import LowStockProduct, LowStockResult, StockCheckResult, StockStatus
from inventory_mcp.validation import require_text


def stock_status(stock_quantity: int, low_stock_threshold: int) -> StockStatus:
    if stock_quantity <= 0:
        return "out_of_stock"
    if stock_quantity <= low_stock_threshold:
        return "low_stock"
    return "in_stock"


def check_stock(product_id: int | None = None, product_name: str | None = None,
                db_path: str | Path | None = None) -> StockCheckResult:
    if (product_id is None) == (product_name is None):
        raise InvalidInputError("Provide exactly one of product_id or product_name.")

    with get_connection(db_path, read_only=True) as conn:
        if product_id is not None:
            product = queries.get_product_by_id(conn, product_id)
        else:
            name = require_text(product_name, "product_name")
            matches = queries.find_products_by_name(conn, name)
            if not matches:
                raise ProductNotFoundError(
                    f"No product found matching the name '{name}'. Try search_products to find the right name."
                )
            if len(matches) > 1:
                options = "; ".join(f"{m['product_name']} (product_id {m['product_id']})" for m in matches)
                raise AmbiguousProductError(
                    f"'{name}' matches several products: {options}. Call check_stock again with a product_id."
                )
            product = matches[0]

    qty, threshold = product["stock_quantity"], product["low_stock_threshold"]
    return StockCheckResult(
        product_id=product["product_id"],
        product_name=product["product_name"],
        stock_quantity=qty,
        in_stock=qty > 0,
        low_stock_threshold=threshold,
        stock_status=stock_status(qty, threshold),
    )


LOW_STOCK_LIST_CAP = 100  # most products returned in one result; `truncated` tells the caller if more exist


def get_low_stock_products(db_path: str | Path | None = None) -> LowStockResult:
    with get_connection(db_path, read_only=True) as conn:
        rows = queries.get_low_stock_products(conn, limit=LOW_STOCK_LIST_CAP)
        total = queries.count_low_stock_products(conn)
    products = [
        LowStockProduct(**r, stock_status=stock_status(r["stock_quantity"], r["low_stock_threshold"]))
        for r in rows
    ]
    return LowStockResult(count=len(products), total_low_stock=total, truncated=total > len(products), products=products)
