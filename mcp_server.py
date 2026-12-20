"""Business Inventory & Sales MCP server (FastMCP, official MCP Python SDK).

Start it:        python mcp_server.py
Discover tools:  python mcp_client.py list
Try every tool:  python scripts/demo_client.py

This server talks over STDIO: an MCP client starts it as a subprocess and
exchanges JSON-RPC messages through stdin/stdout. Therefore:
  * NEVER use print() in this project's server code (stdout is the protocol channel).
  * Logging goes to stderr.

All tools are read-only and use the existing SQLite database (path comes from
.env / DB_PATH and is never sent to clients).
"""

import logging
import os
import sys
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BeforeValidator, Field

from inventory_mcp.config import get_db_path
from inventory_mcp.errors import (
    AmbiguousProductError,
    DatabaseError,
    InvalidInputError,
    ProductNotFoundError,
)
from inventory_mcp.server.schemas import (
    LowStockResult,
    ProductDetails,
    SalesSummary,
    SearchProductsResult,
    StockCheckResult,
)
from inventory_mcp.server.services import product_service, report_service, stock_service

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_requested_level = os.getenv("LOG_LEVEL", "WARNING").strip().upper()
LOG_LEVEL = _requested_level if _requested_level in VALID_LOG_LEVELS else "WARNING"  # set LOG_LEVEL=INFO to see requests
logging.basicConfig(level=LOG_LEVEL, stream=sys.stderr, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("inventory_mcp.server")
if _requested_level != LOG_LEVEL:  # a typo in .env must not stop the server from starting
    logger.warning("Ignoring invalid LOG_LEVEL %r (use one of %s); using WARNING.", _requested_level, ", ".join(VALID_LOG_LEVELS))

mcp = FastMCP(
    "inventory-assistant",
    log_level=LOG_LEVEL,
    instructions=(
        "Read-only tools for a small electronics business: search products, view product details, "
        "check stock, list low-stock products and summarize sales. Use search_products first when "
        "you only know a product name or category."
    ),
)

def _reject_bool(value):
    """Pydantic would silently turn true/false into 1/0 for integer fields; that is never intended."""
    if isinstance(value, bool):
        raise ValueError("must be a whole number, not true/false")
    return value


# Put this AFTER Field(...) in Annotated[...]: the JSON schema sent to clients stays {"type": "integer", "minimum": ...}.
NO_BOOL = BeforeValidator(_reject_bool)

# Every tool only reads data and has no side effects. Clients can use these hints.
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def _run(func, **kwargs):
    """Call a service function and turn any failure into a safe, readable tool error.

    FastMCP sends a ToolError message back to the client as a tool result with
    isError=true. Anything unexpected is logged here (stderr) but only a generic
    message goes to the client, so internal details (file paths, SQL) never leak.
    """
    try:
        return func(**kwargs)
    except (InvalidInputError, ProductNotFoundError, AmbiguousProductError) as exc:
        raise ToolError(str(exc)) from exc
    except DatabaseError as exc:
        logger.error("Database error in %s: %s", func.__name__, exc)
        raise ToolError(
            "The inventory database is currently unavailable. Make sure it has been initialized, then try again."
        ) from exc
    except Exception as exc:  # last-resort safety net
        logger.exception("Unexpected error in %s", func.__name__)
        raise ToolError("An unexpected internal error occurred.") from exc


@mcp.tool(annotations=READ_ONLY)
def search_products(
    query: Annotated[str, Field(min_length=1, max_length=100,
                                description="Text to look for in the product name or category, e.g. 'mouse' or 'laptop'. Partial words work.")],
    category: Annotated[str | None, Field(max_length=100,
                                          description="Optional exact category to narrow results, e.g. 'Audio'.")] = None,
    limit: Annotated[int, Field(ge=1, le=50, description="Maximum number of products to return."), NO_BOOL] = 10,
) -> SearchProductsResult:
    """Search the product catalog by name or category (case-insensitive, partial matching).

    Returns matching products with id, name, category, price and stock quantity.
    An empty list (count 0) means nothing matched; it is not an error.
    IMPORTANT: if `truncated` is true the list is partial (total_matches is the real number of matches);
    do not total or compare using a partial list - call again with a larger limit or a narrower query.
    """
    return _run(product_service.search_products, query=query, category=category, limit=limit)


@mcp.tool(annotations=READ_ONLY)
def get_product_details(
    product_id: Annotated[int, Field(ge=1, description="The product's numeric id (see search_products)."), NO_BOOL],
) -> ProductDetails:
    """Get everything known about one product: description, price, stock, low-stock threshold,
    stock status, and its all-time sales (units, revenue, last sale date).

    Returns an error if no product has that id.
    """
    return _run(product_service.get_product_details, product_id=product_id)


@mcp.tool(annotations=READ_ONLY)
def check_stock(
    product_id: Annotated[int | None, Field(ge=1, description="Product id. Provide this OR product_name."), NO_BOOL] = None,
    product_name: Annotated[str | None, Field(min_length=1, max_length=100,
                                              description="Product name (exact or unique partial). Provide this OR product_id.")] = None,
) -> StockCheckResult:
    """Check the available quantity of ONE product and whether it is in stock.

    Provide exactly one of product_id or product_name. stock_status is 'out_of_stock'
    (0 units), 'low_stock' (at or below its threshold) or 'in_stock'. If a name matches
    several products, an error lists them so you can retry with a product_id.
    """
    return _run(stock_service.check_stock, product_id=product_id, product_name=product_name)


@mcp.tool(annotations=READ_ONLY)
def get_low_stock_products() -> LowStockResult:
    """List every product whose stock is at or below its own low-stock threshold.

    Returns name, available stock and threshold for each, most urgent (lowest stock) first.
    Products with 0 units have stock_status 'out_of_stock'. If `truncated` is true the list is partial
    (total_low_stock is the real number).
    """
    return _run(stock_service.get_low_stock_products)


@mcp.tool(annotations=READ_ONLY)
def get_sales_summary(
    start_date: Annotated[str | None, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                                            description="Optional first day to include, format YYYY-MM-DD.")] = None,
    end_date: Annotated[str | None, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$",
                                          description="Optional last day to include, format YYYY-MM-DD.")] = None,
) -> SalesSummary:
    """Summarize sales: total revenue, total units sold, and sales grouped by product.

    Without dates it covers all recorded sales. Both dates are inclusive and optional.
    A period with no sales returns zeros and an empty list, not an error.
    """
    return _run(report_service.get_sales_summary, start_date=start_date, end_date=end_date)


def main() -> None:
    if not get_db_path().exists():
        logger.warning("Database file not found. Run: python scripts/seed_db.py")
    logger.info("Starting inventory MCP server (stdio transport)")  # shown only with LOG_LEVEL=INFO
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
