"""Typed results returned by the MCP tools.

FastMCP turns these Pydantic models into a JSON "output schema" that is sent to
clients during tool discovery, and every tool result is checked against it.
That is what makes the results structured and predictable.
"""

from typing import Literal

from pydantic import BaseModel, Field

StockStatus = Literal["in_stock", "low_stock", "out_of_stock"]


class ProductSummary(BaseModel):
    product_id: int
    product_name: str
    category: str
    price: float = Field(description="Unit price in dollars")
    stock_quantity: int


class SearchProductsResult(BaseModel):
    query: str
    category_filter: str | None
    limit: int
    count: int = Field(description="Number of products returned in this result (0 means no match)")
    total_matches: int = Field(description="Number of products that match in the whole catalog, ignoring the limit")
    truncated: bool = Field(description="True when total_matches is larger than count: the list is PARTIAL")
    products: list[ProductSummary]


class ProductDetails(BaseModel):
    product_id: int
    product_name: str
    category: str
    description: str
    price: float
    stock_quantity: int
    low_stock_threshold: int
    stock_status: StockStatus
    total_units_sold: int = Field(description="All-time units sold")
    total_revenue: float = Field(description="All-time sales revenue")
    last_sale_date: str | None = Field(description="YYYY-MM-DD of the latest sale, or null if never sold")


class StockCheckResult(BaseModel):
    product_id: int
    product_name: str
    stock_quantity: int
    in_stock: bool
    low_stock_threshold: int
    stock_status: StockStatus


class LowStockProduct(BaseModel):
    product_id: int
    product_name: str
    category: str
    stock_quantity: int
    low_stock_threshold: int
    stock_status: StockStatus


class LowStockResult(BaseModel):
    count: int = Field(description="Number of products returned in this result")
    total_low_stock: int = Field(description="Number of low-stock products in the whole catalog")
    truncated: bool = Field(description="True when total_low_stock is larger than count: the list is PARTIAL")
    products: list[LowStockProduct] = Field(description="Most urgent first (lowest stock)")


class ProductSales(BaseModel):
    product_id: int
    product_name: str
    category: str
    units_sold: int
    revenue: float
    transactions: int = Field(description="Number of sale records")


class SalesSummary(BaseModel):
    start_date: str | None = Field(description="Start filter used (inclusive), null = no lower limit")
    end_date: str | None = Field(description="End filter used (inclusive), null = no upper limit")
    total_revenue: float
    total_units_sold: int
    total_transactions: int
    products_sold: int = Field(description="Number of different products that sold")
    sales_by_product: list[ProductSales] = Field(description="Highest revenue first")
