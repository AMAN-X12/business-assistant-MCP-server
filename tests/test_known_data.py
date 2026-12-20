"""Correctness against a tiny database whose numbers are calculated BY HAND (see KNOWN_* in conftest.py).

Requirements covered: 3 (search), 4 (details / invalid ids), 5 (stock quantities), 6 (low-stock thresholds),
7 (sales revenue). Because the expected values are written out literally, these tests would catch a wrong SQL query
even if the code and the sample data happened to agree.
"""

import pytest

from inventory_mcp.database.connection import execute, get_connection
from inventory_mcp.errors import AmbiguousProductError, InvalidInputError, ProductNotFoundError
from inventory_mcp.server.services import product_service, report_service, stock_service
from mcp_client import MCPClient


# =======================================================================================
# 3. product search
# =======================================================================================
def names(result):
    return [p.product_name for p in result.products]


def test_search_partial_name_match_is_sorted_by_name(known_db):
    assert names(product_service.search_products("alpha", db_path=known_db)) == ["Alpha Laptop", "Alpha Laptop Pro"]


@pytest.mark.parametrize("text", ["ALPHA", "alpha", "AlPhA", "lph", "laptop pro"])
def test_search_is_case_insensitive_and_partial(known_db, text):
    assert names(product_service.search_products(text, db_path=known_db))[-1] == "Alpha Laptop Pro"


def test_search_by_category_name(known_db):
    assert names(product_service.search_products("accessories", db_path=known_db)) == ["Delta Cable", "Epsilon Dock", "Gamma Mouse"]


def test_search_category_filter_narrows_results(known_db):
    everything = product_service.search_products("a", db_path=known_db)
    only_phones = product_service.search_products("a", category="phones", db_path=known_db)
    assert everything.count == 6 and names(only_phones) == ["Beta Phone"] and only_phones.category_filter == "phones"


def test_search_limit_is_respected(known_db):
    r = product_service.search_products("a", limit=2, db_path=known_db)
    assert r.count == 2 and r.limit == 2 and len(r.products) == 2


def test_search_returns_correct_fields(known_db):
    (mouse,) = product_service.search_products("gamma", db_path=known_db).products
    assert (mouse.product_id, mouse.category, mouse.price, mouse.stock_quantity) == (3, "Accessories", 20.0, 6)


def test_search_reports_when_the_list_is_partial(known_db):
    partial = product_service.search_products("a", limit=2, db_path=known_db)
    assert (partial.count, partial.total_matches, partial.truncated) == (2, 6, True)       # 6 products, 2 shown
    complete = product_service.search_products("a", limit=6, db_path=known_db)
    assert (complete.count, complete.total_matches, complete.truncated) == (6, 6, False)
    nothing = product_service.search_products("zzz", db_path=known_db)
    assert (nothing.count, nothing.total_matches, nothing.truncated) == (0, 0, False)


@pytest.mark.parametrize("text", ["zzz", "%", "_", "alpha%laptop", "'; DROP TABLE products; --"])
def test_search_without_matches_returns_empty_list_not_error(known_db, text):
    result = product_service.search_products(text, db_path=known_db)
    assert result.count == 0 and result.products == []


# =======================================================================================
# 4. product details & invalid ids
# =======================================================================================
def test_details_with_sales_history(known_db):
    d = product_service.get_product_details(3, db_path=known_db)     # Gamma Mouse: 5 + 3 units at $20
    assert (d.product_name, d.category, d.price, d.stock_quantity, d.low_stock_threshold) == ("Gamma Mouse", "Accessories", 20.0, 6, 5)
    assert (d.total_units_sold, d.total_revenue, d.last_sale_date, d.stock_status) == (8, 160.0, "2026-12-10", "in_stock")


def test_details_for_product_that_never_sold(known_db):
    d = product_service.get_product_details(5, db_path=known_db)
    assert (d.total_units_sold, d.total_revenue, d.last_sale_date) == (0, 0.0, None)


@pytest.mark.parametrize("bad_id", [0, -1, 999, 10**9])
def test_details_of_nonexistent_or_impossible_ids(known_db, bad_id):
    expected = ProductNotFoundError if bad_id > 0 else InvalidInputError
    with pytest.raises(expected):
        product_service.get_product_details(bad_id, db_path=known_db)


@pytest.mark.parametrize("bad_id", ["1", 1.5, None, True, [1]])
def test_details_rejects_wrong_types(known_db, bad_id):
    with pytest.raises(InvalidInputError):
        product_service.get_product_details(bad_id, db_path=known_db)


def test_not_found_message_names_the_id(known_db):
    with pytest.raises(ProductNotFoundError, match="999"):
        product_service.get_product_details(999, db_path=known_db)


# =======================================================================================
# 5. stock quantities
# =======================================================================================
@pytest.mark.parametrize("product_id, quantity, in_stock, status", [
    (1, 10, True, "in_stock"),
    (2, 5, True, "low_stock"),
    (3, 6, True, "in_stock"),
    (4, 0, False, "out_of_stock"),
    (5, 1, True, "low_stock"),
    (6, 4, True, "low_stock"),
])
def test_check_stock_returns_exact_quantity_and_status(known_db, product_id, quantity, in_stock, status):
    r = stock_service.check_stock(product_id=product_id, db_path=known_db)
    assert (r.stock_quantity, r.in_stock, r.stock_status) == (quantity, in_stock, status)


def test_check_stock_by_name_matches_by_id(known_db):
    assert stock_service.check_stock(product_name="BETA PHONE", db_path=known_db) == stock_service.check_stock(product_id=2, db_path=known_db)


def test_check_stock_exact_name_beats_partial_match(known_db):
    assert stock_service.check_stock(product_name="alpha laptop", db_path=known_db).product_id == 1   # not "Alpha Laptop Pro"


def test_check_stock_unique_partial_name(known_db):
    assert stock_service.check_stock(product_name="dock", db_path=known_db).product_id == 5


def test_check_stock_ambiguous_name_lists_candidates(known_db):
    with pytest.raises(AmbiguousProductError) as info:
        stock_service.check_stock(product_name="alpha", db_path=known_db)
    assert "Alpha Laptop (product_id 1)" in str(info.value) and "Alpha Laptop Pro (product_id 6)" in str(info.value)


def test_check_stock_reflects_database_changes(known_db):
    with get_connection(known_db) as conn:
        execute(conn, "UPDATE products SET stock_quantity = 42 WHERE product_id = 3")
    assert stock_service.check_stock(product_id=3, db_path=known_db).stock_quantity == 42


# =======================================================================================
# 6. low-stock detection uses each product's own threshold
# =======================================================================================
def test_low_stock_selects_exactly_the_right_products_in_urgency_order(known_db):
    r = stock_service.get_low_stock_products(db_path=known_db)
    assert [(p.product_id, p.stock_quantity, p.low_stock_threshold, p.stock_status) for p in r.products] == [
        (4, 0, 0, "out_of_stock"),   # 0 <= 0
        (5, 1, 3, "low_stock"),      # 1 <= 3
        (6, 4, 4, "low_stock"),      # 4 <= 4  (equal counts as low)
        (2, 5, 5, "low_stock"),      # 5 <= 5  (equal counts as low)
    ]
    assert r.count == 4


def test_products_just_above_their_threshold_are_not_low(known_db):
    ids = {p.product_id for p in stock_service.get_low_stock_products(db_path=known_db).products}
    assert 3 not in ids          # 6 > 5
    assert 1 not in ids          # 10 > 5


def test_each_product_uses_its_own_threshold_not_a_global_one(known_db):
    low = {p.product_id: p.low_stock_threshold for p in stock_service.get_low_stock_products(db_path=known_db).products}
    assert low == {4: 0, 5: 3, 6: 4, 2: 5}


def test_raising_a_threshold_adds_the_product_and_lowering_stock_removes_it(known_db):
    with get_connection(known_db) as conn:
        execute(conn, "UPDATE products SET low_stock_threshold = 6 WHERE product_id = 3")   # 6 <= 6 -> now low
        execute(conn, "UPDATE products SET stock_quantity = 6 WHERE product_id = 2")        # 6 > 5   -> no longer low
    ids = {p.product_id for p in stock_service.get_low_stock_products(db_path=known_db).products}
    assert ids == {3, 4, 5, 6}


def test_low_stock_reports_when_the_list_is_partial(known_db, monkeypatch):
    full = stock_service.get_low_stock_products(db_path=known_db)
    assert (full.count, full.total_low_stock, full.truncated) == (4, 4, False)
    monkeypatch.setattr(stock_service, "LOW_STOCK_LIST_CAP", 3)
    partial = stock_service.get_low_stock_products(db_path=known_db)
    assert (partial.count, partial.total_low_stock, partial.truncated) == (3, 4, True)
    assert [p.product_id for p in partial.products] == [4, 5, 6]          # the most urgent three are kept


def test_no_low_stock_gives_empty_result(known_db):
    with get_connection(known_db) as conn:
        execute(conn, "UPDATE products SET stock_quantity = 1000")
    r = stock_service.get_low_stock_products(db_path=known_db)
    assert (r.count, r.total_low_stock, r.truncated, r.products) == (0, 0, False, [])


# =======================================================================================
# 7. sales summaries calculate the right revenue
# =======================================================================================
#  Sales:  P1: 2 x 1000 (Dec 1), 1 x 1000 (Dec 10) | P2: 1 x 500 (Dec 1) | P3: 5 x 20 (Dec 2), 3 x 20 (Dec 10)
#          P4: 10 x 9.99 (Nov 30)
def test_all_time_totals(known_db):
    s = report_service.get_sales_summary(db_path=known_db)
    assert s.total_revenue == pytest.approx(3759.90)    # 2000 + 500 + 100 + 60 + 1000 + 99.90
    assert s.total_units_sold == 22                      # 2 + 1 + 5 + 3 + 1 + 10
    assert s.total_transactions == 6 and s.products_sold == 4
    assert (s.start_date, s.end_date) == (None, None)


def test_sales_grouped_by_product_highest_revenue_first(known_db):
    rows = [(p.product_id, p.product_name, p.units_sold, round(p.revenue, 2), p.transactions)
            for p in report_service.get_sales_summary(db_path=known_db).sales_by_product]
    assert rows == [
        (1, "Alpha Laptop", 3, 3000.00, 2),
        (2, "Beta Phone", 1, 500.00, 1),
        (3, "Gamma Mouse", 8, 160.00, 2),
        (4, "Delta Cable", 10, 99.90, 1),
    ]


def test_revenue_uses_the_price_at_time_of_sale_not_todays_catalog_price(known_db):
    delta = next(p for p in report_service.get_sales_summary(db_path=known_db).sales_by_product if p.product_id == 4)
    assert delta.revenue == pytest.approx(99.90)         # NOT 10 x 10.00 = 100.00


@pytest.mark.parametrize("start, end, revenue, units, transactions, products", [
    ("2026-12-01", "2026-12-01", 2500.00, 3, 2, 2),      # single day, inclusive on both ends
    ("2026-12-10", "2026-12-10", 1060.00, 4, 2, 2),
    ("2026-12-02", "2026-12-10", 1160.00, 9, 3, 2),      # Dec 2 .. Dec 10 inclusive
    ("2026-12-02", None, 1160.00, 9, 3, 2),              # start only
    (None, "2026-12-01", 2599.90, 13, 3, 3),             # end only: Nov 30 + Dec 1
    ("2026-11-30", "2026-11-30", 99.90, 10, 1, 1),
    ("2026-12-03", "2026-12-09", 0.00, 0, 0, 0),         # gap with no sales
    ("2027-01-01", "2027-12-31", 0.00, 0, 0, 0),         # future
    ("2000-01-01", "2030-01-01", 3759.90, 22, 6, 4),     # wide range == everything
])
def test_date_filters(known_db, start, end, revenue, units, transactions, products):
    s = report_service.get_sales_summary(start_date=start, end_date=end, db_path=known_db)
    assert s.total_revenue == pytest.approx(revenue)
    assert (s.total_units_sold, s.total_transactions, s.products_sold) == (units, transactions, products)
    assert (s.start_date, s.end_date) == (start, end)


@pytest.mark.parametrize("start, end", [(None, None), ("2026-12-01", "2026-12-02"), ("2026-12-10", None), (None, "2026-12-01")])
def test_grouped_figures_always_add_up_to_the_totals(known_db, start, end):
    s = report_service.get_sales_summary(start_date=start, end_date=end, db_path=known_db)
    assert sum(p.revenue for p in s.sales_by_product) == pytest.approx(s.total_revenue)
    assert sum(p.units_sold for p in s.sales_by_product) == s.total_units_sold
    assert sum(p.transactions for p in s.sales_by_product) == s.total_transactions
    assert len(s.sales_by_product) == s.products_sold


def test_empty_sales_table_gives_zeros_not_errors(known_db):
    with get_connection(known_db) as conn:
        execute(conn, "DELETE FROM sales")
    s = report_service.get_sales_summary(db_path=known_db)
    assert (s.total_revenue, s.total_units_sold, s.total_transactions, s.sales_by_product) == (0, 0, 0, [])


# =======================================================================================
# The same hand-calculated numbers, end to end through the real MCP server
# =======================================================================================
@pytest.mark.integration
async def test_end_to_end_numbers_through_the_mcp_server(known_db):
    async with MCPClient(env={"DB_PATH": str(known_db)}) as client:
        revenue = (await client.call_tool("get_sales_summary", {"start_date": "2026-12-02", "end_date": "2026-12-10"})).data
        low = (await client.call_tool("get_low_stock_products")).data
        stock = (await client.call_tool("check_stock", {"product_name": "beta phone"})).data
        found = (await client.call_tool("search_products", {"query": "alpha"})).data
        partial = (await client.call_tool("search_products", {"query": "a", "limit": 2})).data
        missing = await client.call_tool("get_product_details", {"product_id": 999})
        ambiguous = await client.call_tool("check_stock", {"product_name": "alpha"})
    assert revenue["total_revenue"] == pytest.approx(1160.00) and revenue["total_units_sold"] == 9
    assert [p["product_id"] for p in low["products"]] == [4, 5, 6, 2]
    assert (stock["stock_quantity"], stock["stock_status"], stock["in_stock"]) == (5, "low_stock", True)
    assert [p["product_name"] for p in found["products"]] == ["Alpha Laptop", "Alpha Laptop Pro"]
    assert (partial["count"], partial["total_matches"], partial["truncated"]) == (2, 6, True)   # the model is told it is partial
    assert missing.is_error and "No product found with product_id 999" in missing.error_message
    assert ambiguous.is_error and "product_id 6" in ambiguous.error_message
