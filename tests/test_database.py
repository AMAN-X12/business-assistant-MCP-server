"""Phase 2 tests: schema, seeding, validation, queries and error handling."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from inventory_mcp.database import queries
from inventory_mcp.database.connection import execute, fetch_all, fetch_one, get_connection
from inventory_mcp.database.seed import SAMPLE_PRODUCTS, SAMPLE_SALES_COUNT, initialize_database
from inventory_mcp.database.seed import main as seed_main
from inventory_mcp.errors import DatabaseError, InvalidInputError, ProductNotFoundError


# ---------- schema & seeding ----------
def test_tables_and_columns_exist(db_path):
    with get_connection(db_path, read_only=True) as conn:
        products = [c["name"] for c in fetch_all(conn, "PRAGMA table_info(products)")]
        sales = [c["name"] for c in fetch_all(conn, "PRAGMA table_info(sales)")]
    assert products == ["product_id", "product_name", "category", "description", "price",
                        "stock_quantity", "low_stock_threshold"]
    assert sales == ["sale_id", "product_id", "quantity_sold", "unit_price", "total_amount", "sale_date"]


def test_seed_inserts_expected_rows(db_path):
    with get_connection(db_path, read_only=True) as conn:
        assert fetch_one(conn, "SELECT COUNT(*) AS n FROM products")["n"] == len(SAMPLE_PRODUCTS)
        assert fetch_one(conn, "SELECT COUNT(*) AS n FROM sales")["n"] == SAMPLE_SALES_COUNT


def test_seeding_twice_creates_no_duplicates(db_path):
    second = initialize_database(db_path)
    third = initialize_database(db_path)
    assert second["products_added"] == 0 and second["sales_added"] == 0
    assert third["total_products"] == len(SAMPLE_PRODUCTS)
    assert third["total_sales"] == SAMPLE_SALES_COUNT


def test_reseed_keeps_changed_stock_but_reset_restores_it(db_path):
    with get_connection(db_path) as conn:
        execute(conn, "UPDATE products SET stock_quantity = 999 WHERE product_id = 1")
    initialize_database(db_path)  # normal re-run must not overwrite our change
    with get_connection(db_path, read_only=True) as conn:
        assert queries.get_product_by_id(conn, 1)["stock_quantity"] == 999
    initialize_database(db_path, reset=True)  # reset restores sample data
    with get_connection(db_path, read_only=True) as conn:
        assert queries.get_product_by_id(conn, 1)["stock_quantity"] == 14


def test_sales_totals_are_consistent_and_reference_real_products(db_path):
    with get_connection(db_path, read_only=True) as conn:
        bad = fetch_all(conn, "SELECT sale_id FROM sales WHERE abs(total_amount - quantity_sold * unit_price) >= 0.005")
        orphans = fetch_all(conn, "SELECT s.sale_id FROM sales s LEFT JOIN products p USING (product_id) WHERE p.product_id IS NULL")
    assert bad == [] and orphans == []


# ---------- constraints ----------
def test_database_rejects_negative_price(db_path):
    with pytest.raises(DatabaseError):
        with get_connection(db_path) as conn:
            execute(conn, "INSERT INTO products (product_name, category, price) VALUES ('X', 'Y', -1)")


def test_database_rejects_duplicate_product_name(db_path):
    with pytest.raises(DatabaseError):
        with get_connection(db_path) as conn:
            execute(conn, "INSERT INTO products (product_name, category, price) VALUES ('Dell XPS 13 Laptop', 'Laptops', 1)")


def test_database_rejects_sale_for_unknown_product(db_path):
    with pytest.raises(DatabaseError):
        with get_connection(db_path) as conn:
            execute(conn, "INSERT INTO sales (product_id, quantity_sold, unit_price, total_amount, sale_date) "
                          "VALUES (9999, 1, 10, 10, '2026-01-01')")


def test_database_rejects_wrong_total_and_bad_date(db_path):
    with pytest.raises(DatabaseError):
        with get_connection(db_path) as conn:
            execute(conn, "INSERT INTO sales (product_id, quantity_sold, unit_price, total_amount, sale_date) "
                          "VALUES (1, 2, 10, 99, '2026-01-01')")
    with pytest.raises(DatabaseError):
        with get_connection(db_path) as conn:
            execute(conn, "INSERT INTO sales (product_id, quantity_sold, unit_price, total_amount, sale_date) "
                          "VALUES (1, 1, 10, 10, 'yesterday')")


def test_failed_write_is_rolled_back(db_path):
    with pytest.raises(DatabaseError):
        with get_connection(db_path) as conn:
            execute(conn, "UPDATE products SET stock_quantity = 0 WHERE product_id = 1")
            execute(conn, "UPDATE products SET price = -5 WHERE product_id = 2")  # violates CHECK
    with get_connection(db_path, read_only=True) as conn:
        assert queries.get_product_by_id(conn, 1)["stock_quantity"] == 14  # first update undone


# ---------- connection errors ----------
def test_read_only_connection_cannot_write(db_path):
    with pytest.raises(DatabaseError):
        with get_connection(db_path, read_only=True) as conn:
            execute(conn, "UPDATE products SET price = 1 WHERE product_id = 1")


def test_missing_database_gives_clear_error(tmp_path):
    with pytest.raises(DatabaseError, match="not found"):
        with get_connection(tmp_path / "nope.db", read_only=True):
            pass


# ---------- queries ----------
def test_search_products_by_name_and_category(db_path):
    with get_connection(db_path, read_only=True) as conn:
        assert [p["product_name"] for p in queries.search_products(conn, "macbook")] == ["Apple MacBook Air 13-inch"]
        assert [p["product_name"] for p in queries.search_products(conn, "wireless")] == ["Logitech M185 Wireless Mouse"]
        assert queries.search_products(conn, "ultrabook") == []  # only appears in a description: not searched
        audio = queries.search_products(conn, "audio")
        assert audio and all(p["category"] == "Audio" for p in audio)
        assert queries.search_products(conn, "mouse", category="accessories")  # case-insensitive category
        assert queries.search_products(conn, "mouse", category="Laptops") == []
        assert queries.search_products(conn, "zzz-no-match") == []


def test_search_treats_percent_as_plain_text(db_path):
    with get_connection(db_path, read_only=True) as conn:
        assert queries.search_products(conn, "%") == []  # no product contains a literal %


def test_search_respects_limit(db_path):
    with get_connection(db_path, read_only=True) as conn:
        assert len(queries.search_products(conn, "a", limit=3)) == 3


def test_get_product_by_id(db_path):
    with get_connection(db_path, read_only=True) as conn:
        product = queries.get_product_by_id(conn, 3)
        assert product["product_name"] == "Apple MacBook Air 13-inch"
        assert product["price"] == 1099.00
        with pytest.raises(ProductNotFoundError):
            queries.get_product_by_id(conn, 9999)


def test_list_categories(db_path):
    with get_connection(db_path, read_only=True) as conn:
        cats = {c["category"]: c["product_count"] for c in queries.list_categories(conn)}
    assert cats["Laptops"] == 4 and sum(cats.values()) == len(SAMPLE_PRODUCTS)


def test_low_stock_uses_each_products_threshold(db_path):
    with get_connection(db_path, read_only=True) as conn:
        low = queries.get_low_stock_products(conn)
    ids = {p["product_id"] for p in low}
    assert {3, 6, 7, 12, 15, 17, 19, 24, 28} == ids
    assert all(p["stock_quantity"] <= p["low_stock_threshold"] for p in low)
    assert low[0]["stock_quantity"] == 0  # most urgent first


def test_low_stock_with_custom_threshold(db_path):
    with get_connection(db_path, read_only=True) as conn:
        out_of_stock = queries.get_low_stock_products(conn, threshold=0)
    assert {p["product_id"] for p in out_of_stock} == {7, 17}


def test_sales_totals_respect_the_period(db_path):
    with get_connection(db_path, read_only=True) as conn:
        totals = queries.get_sales_totals(conn, days=365)
        assert totals["total_sales"] == SAMPLE_SALES_COUNT and totals["total_revenue"] > 0
        assert queries.get_sales_totals(conn, days=7)["total_sales"] < totals["total_sales"]


# ---------- input validation ----------
@pytest.mark.parametrize("bad_query", ["", "   ", None, 123, "x" * 101])
def test_search_rejects_bad_query(db_path, bad_query):
    with get_connection(db_path, read_only=True) as conn:
        with pytest.raises(InvalidInputError):
            queries.search_products(conn, bad_query)


@pytest.mark.parametrize("bad_limit", [0, -1, 51, "10", 2.5, True])
def test_search_rejects_bad_limit(db_path, bad_limit):
    with get_connection(db_path, read_only=True) as conn:
        with pytest.raises(InvalidInputError):
            queries.search_products(conn, "mouse", limit=bad_limit)


@pytest.mark.parametrize("bad_id", [0, -5, "1", None, 1.5, True])
def test_get_product_rejects_bad_id(db_path, bad_id):
    with get_connection(db_path, read_only=True) as conn:
        with pytest.raises(InvalidInputError):
            queries.get_product_by_id(conn, bad_id)


@pytest.mark.parametrize("bad_days", [0, 366, -1, "30"])
def test_sales_totals_rejects_bad_days(db_path, bad_days):
    with get_connection(db_path, read_only=True) as conn:
        with pytest.raises(InvalidInputError):
            queries.get_sales_totals(conn, days=bad_days)


def test_low_stock_rejects_negative_threshold(db_path):
    with get_connection(db_path, read_only=True) as conn:
        with pytest.raises(InvalidInputError):
            queries.get_low_stock_products(conn, threshold=-1)


def test_sql_injection_attempt_is_harmless(db_path):
    with get_connection(db_path, read_only=True) as conn:
        assert queries.search_products(conn, "'; DROP TABLE products; --") == []
        assert len(queries.search_products(conn, "mouse")) > 0  # table still there


# ---------- command-line entry points (seed_db.py / inspect_db.py) ----------
ROOT = Path(__file__).resolve().parent.parent


def test_seed_cli_creates_database_and_is_repeatable(tmp_path, capsys):
    db = tmp_path / "cli.db"
    assert seed_main(["--db-path", str(db)]) == 0
    first = capsys.readouterr().out
    assert "Products added: 30 (total 30)" in first and "Sales added:    150 (total 150)" in first
    assert seed_main(["--db-path", str(db)]) == 0
    second = capsys.readouterr().out
    assert "Products added: 0 (total 30)" in second and "Sales added:    0 (total 150)" in second


def test_seed_cli_reset_restores_original_data(tmp_path, capsys):
    db = tmp_path / "cli.db"
    seed_main(["--db-path", str(db)])
    with get_connection(db) as conn:
        execute(conn, "DELETE FROM sales")
        execute(conn, "UPDATE products SET stock_quantity = 999")
    capsys.readouterr()
    assert seed_main(["--db-path", str(db), "--reset"]) == 0
    assert "Sales added:    150 (total 150)" in capsys.readouterr().out
    with get_connection(db, read_only=True) as conn:
        assert queries.get_product_by_id(conn, 1)["stock_quantity"] == 14


def test_seed_cli_reports_unwritable_location_without_traceback(tmp_path, capsys):
    blocker = tmp_path / "a-file"
    blocker.write_text("not a folder")
    assert seed_main(["--db-path", str(blocker / "sub" / "x.db")]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("ERROR:") and "Traceback" not in captured.err


def run_script(script, db):
    env = {**os.environ, "DB_PATH": str(db)}
    return subprocess.run([sys.executable, f"scripts/{script}"], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)


def test_scripts_work_end_to_end_on_a_temporary_database(tmp_path):
    db = tmp_path / "scripts.db"
    seeded = run_script("seed_db.py", db)
    assert seeded.returncode == 0 and "Products added: 30" in seeded.stdout
    inspected = run_script("inspect_db.py", db)
    assert inspected.returncode == 0
    for expected in ("products", "sales", "Low-stock products:", "Google Pixel 8", "Last 30 days:"):
        assert expected in inspected.stdout


def test_inspect_script_reports_missing_database_cleanly(tmp_path):
    result = run_script("inspect_db.py", tmp_path / "missing.db")
    assert result.returncode == 1 and "Database file not found" in result.stderr and "Traceback" not in result.stderr


# ---------- the database itself rejects impossible dates ----------
@pytest.mark.parametrize("bad_date", ["2026-13-45", "2026-02-30", "2026-1-5", "20261201", "2026-12-01 10:00", "yesterday", ""])
def test_database_rejects_impossible_or_malformed_dates(db_path, bad_date):
    with pytest.raises(DatabaseError):
        with get_connection(db_path) as conn:
            execute(conn, "INSERT INTO sales (product_id, quantity_sold, unit_price, total_amount, sale_date) "
                          "VALUES (1, 1, 10, 10, ?)", (bad_date,))


@pytest.mark.parametrize("good_date", ["2026-12-01", "2028-02-29", "1999-01-31"])
def test_database_accepts_real_dates(db_path, good_date):
    with get_connection(db_path) as conn:
        execute(conn, "INSERT INTO sales (product_id, quantity_sold, unit_price, total_amount, sale_date) "
                      "VALUES (1, 1, 10, 10, ?)", (good_date,))


# ---------- paths and broken databases ----------
@pytest.mark.parametrize("folder, name", [
    ("my data", "inventory #1 %20 &+'.db"),              # spaces, '#', '%20', '&', '+', quote: legal on every OS
    ("ünï code", "db.db"),                                # non-ASCII folder name
    pytest.param("my data", "inventory #1 ?x%20.db",      # '?' is not allowed in Windows file names
                 marks=pytest.mark.skipif(sys.platform == "win32", reason="'?' is illegal in Windows file names")),
])
def test_read_only_open_works_for_paths_with_spaces_and_special_characters(tmp_path, folder, name):
    path = tmp_path / folder / name
    initialize_database(path)
    with get_connection(path, read_only=True) as conn:
        assert fetch_one(conn, "SELECT COUNT(*) AS n FROM products")["n"] == len(SAMPLE_PRODUCTS)


@pytest.mark.parametrize("content", [b"", b"this is definitely not a sqlite file" * 40])
def test_corrupt_or_empty_database_files_give_database_error(tmp_path, content):
    path = tmp_path / "broken.db"
    path.write_bytes(content)
    with pytest.raises(DatabaseError):
        with get_connection(path, read_only=True) as conn:
            queries.search_products(conn, "mouse")


def test_database_without_tables_gives_database_error(tmp_path):
    import sqlite3
    path = tmp_path / "empty-schema.db"
    sqlite3.connect(path).close()
    with pytest.raises(DatabaseError, match="no such table"):
        with get_connection(path, read_only=True) as conn:
            queries.search_products(conn, "mouse")


# ---------- result completeness: callers must be able to tell a list is partial ----------
def test_search_count_matches_ignore_the_limit(db_path):
    with get_connection(db_path, read_only=True) as conn:
        assert len(queries.search_products(conn, "a", limit=3)) == 3
        assert queries.count_search_matches(conn, "a") == 28          # every product whose name/category contains "a"
        assert queries.count_search_matches(conn, "a", category="audio") == 4
        assert queries.count_search_matches(conn, "zzz") == 0


def test_low_stock_count_ignores_the_limit(db_path):
    with get_connection(db_path, read_only=True) as conn:
        assert len(queries.get_low_stock_products(conn, limit=2)) == 2
        assert queries.count_low_stock_products(conn) == 9
        assert queries.count_low_stock_products(conn, threshold=0) == 2
