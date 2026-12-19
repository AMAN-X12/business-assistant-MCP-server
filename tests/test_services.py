"""Service-layer tests (no MCP involved): business logic, validation and errors."""

import pytest

from inventory_mcp.database.connection import fetch_one, get_connection
from inventory_mcp.errors import AmbiguousProductError, InvalidInputError, ProductNotFoundError
from inventory_mcp.server.services import product_service, report_service, stock_service
from inventory_mcp.server.services.stock_service import stock_status


# ---------- stock_status ----------
@pytest.mark.parametrize("qty, threshold, expected", [
    (0, 5, "out_of_stock"), (0, 0, "out_of_stock"), (1, 5, "low_stock"),
    (5, 5, "low_stock"), (6, 5, "in_stock"), (3, 0, "in_stock"),
])
def test_stock_status(qty, threshold, expected):
    assert stock_status(qty, threshold) == expected


# ---------- search_products ----------
def test_search_partial_case_insensitive(db_path):
    result = product_service.search_products("MACBOOK", db_path=db_path)
    assert result.count == 1 and result.products[0].product_name == "Apple MacBook Air 13-inch"


def test_search_by_category_name(db_path):
    result = product_service.search_products("laptops", db_path=db_path)
    assert result.count == 4 and {p.category for p in result.products} == {"Laptops"}  # descriptions are not searched


def test_search_no_match_is_empty_not_error(db_path):
    result = product_service.search_products("zzz", db_path=db_path)
    assert result.count == 0 and result.products == []


def test_search_category_filter_and_limit(db_path):
    result = product_service.search_products("a", category="audio", limit=2, db_path=db_path)
    assert result.count == 2 and all(p.category == "Audio" for p in result.products)


@pytest.mark.parametrize("kwargs", [{"query": ""}, {"query": "  "}, {"query": "x", "limit": 0}, {"query": "x", "limit": 51}])
def test_search_invalid_input(db_path, kwargs):
    with pytest.raises(InvalidInputError):
        product_service.search_products(db_path=db_path, **kwargs)


# ---------- get_product_details ----------
def test_product_details_include_sales_stats(db_path):
    d = product_service.get_product_details(3, db_path=db_path)
    assert d.product_name == "Apple MacBook Air 13-inch" and d.stock_status == "low_stock"
    with get_connection(db_path, read_only=True) as conn:
        row = fetch_one(conn, "SELECT SUM(quantity_sold) AS u, ROUND(SUM(total_amount),2) AS r, MAX(sale_date) AS d FROM sales WHERE product_id=3")
    assert (d.total_units_sold, d.total_revenue, d.last_sale_date) == (row["u"], row["r"], row["d"])


def test_product_details_never_sold_product(db_path):
    with get_connection(db_path) as conn:
        conn.execute("INSERT INTO products (product_name, category, price) VALUES ('Brand New Gadget', 'Misc', 5)")
        new_id = conn.execute("SELECT product_id FROM products WHERE product_name='Brand New Gadget'").fetchone()[0]
    d = product_service.get_product_details(new_id, db_path=db_path)
    assert d.total_units_sold == 0 and d.total_revenue == 0 and d.last_sale_date is None


def test_product_details_not_found_and_invalid(db_path):
    with pytest.raises(ProductNotFoundError):
        product_service.get_product_details(9999, db_path=db_path)
    with pytest.raises(InvalidInputError):
        product_service.get_product_details(0, db_path=db_path)


# ---------- check_stock ----------
def test_check_stock_by_id_and_name(db_path):
    by_id = stock_service.check_stock(product_id=7, db_path=db_path)
    assert by_id.stock_quantity == 0 and by_id.in_stock is False and by_id.stock_status == "out_of_stock"
    by_name = stock_service.check_stock(product_name="google pixel 8", db_path=db_path)  # exact, case-insensitive
    assert by_name.product_id == 7
    partial = stock_service.check_stock(product_name="macbook", db_path=db_path)
    assert partial.product_id == 3 and partial.in_stock is True


def test_check_stock_exact_name_wins_over_partial(db_path):
    # "Dell 24-inch Monitor" is exact even though other names might contain parts of it
    assert stock_service.check_stock(product_name="Dell 24-inch Monitor", db_path=db_path).product_id == 29


def test_check_stock_errors(db_path):
    with pytest.raises(InvalidInputError):
        stock_service.check_stock(db_path=db_path)
    with pytest.raises(InvalidInputError):
        stock_service.check_stock(product_id=1, product_name="x", db_path=db_path)
    with pytest.raises(ProductNotFoundError):
        stock_service.check_stock(product_id=9999, db_path=db_path)
    with pytest.raises(ProductNotFoundError):
        stock_service.check_stock(product_name="unicorn", db_path=db_path)
    with pytest.raises(AmbiguousProductError, match="product_id"):
        stock_service.check_stock(product_name="logitech", db_path=db_path)
    with pytest.raises(InvalidInputError):
        stock_service.check_stock(product_name="   ", db_path=db_path)


# ---------- low stock ----------
def test_low_stock_products(db_path):
    r = stock_service.get_low_stock_products(db_path=db_path)
    assert r.count == 9 == len(r.products)
    assert {p.product_id for p in r.products} == {3, 6, 7, 12, 15, 17, 19, 24, 28}
    assert all(p.stock_quantity <= p.low_stock_threshold for p in r.products)
    assert [p.stock_status for p in r.products[:2]] == ["out_of_stock", "out_of_stock"]


# ---------- sales summary ----------
def test_sales_summary_totals_match_grouping(db_path):
    s = report_service.get_sales_summary(db_path=db_path)
    assert s.total_transactions == 150 and s.start_date is None and s.end_date is None
    assert s.total_units_sold == sum(p.units_sold for p in s.sales_by_product)
    assert s.total_revenue == pytest.approx(sum(p.revenue for p in s.sales_by_product), abs=0.01)
    assert s.products_sold == len(s.sales_by_product)
    revenues = [p.revenue for p in s.sales_by_product]
    assert revenues == sorted(revenues, reverse=True)


def test_sales_summary_date_filters(db_path):
    everything = report_service.get_sales_summary(db_path=db_path)
    with get_connection(db_path, read_only=True) as conn:
        first, last = (fetch_one(conn, "SELECT MIN(sale_date) a, MAX(sale_date) b FROM sales")[k] for k in ("a", "b"))
        one_day = fetch_one(conn, "SELECT COUNT(*) n, SUM(quantity_sold) u FROM sales WHERE sale_date = ?", (last,))
    same_day = report_service.get_sales_summary(start_date=last, end_date=last, db_path=db_path)
    assert same_day.total_transactions == one_day["n"] and same_day.total_units_sold == one_day["u"]  # inclusive bounds
    full_range = report_service.get_sales_summary(start_date=first, end_date=last, db_path=db_path)
    assert full_range.total_revenue == everything.total_revenue
    only_start = report_service.get_sales_summary(start_date=last, db_path=db_path)
    assert only_start.total_transactions == one_day["n"]


def test_sales_summary_empty_period_is_zeros(db_path):
    s = report_service.get_sales_summary(start_date="2000-01-01", end_date="2000-01-31", db_path=db_path)
    assert (s.total_revenue, s.total_units_sold, s.total_transactions, s.products_sold) == (0, 0, 0, 0)
    assert s.sales_by_product == []


@pytest.mark.parametrize("start, end", [("12/01/2026", None), ("2026-13-01", None), ("2026-02-30", None),
                                        ("20261201", None), (None, "tomorrow"), ("2026-12-31", "2026-12-01")])
def test_sales_summary_invalid_dates(db_path, start, end):
    with pytest.raises(InvalidInputError):
        report_service.get_sales_summary(start_date=start, end_date=end, db_path=db_path)


def test_date_filter_is_not_sql_injectable(db_path):
    with pytest.raises(InvalidInputError):
        report_service.get_sales_summary(start_date="2026-01-01' OR '1'='1", db_path=db_path)
