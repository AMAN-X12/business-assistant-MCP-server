"""Print a quick overview of the database (read-only).

Usage (from the project root):
    python scripts/inspect_db.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from inventory_mcp.config import get_db_path  # noqa: E402
from inventory_mcp.database import queries  # noqa: E402
from inventory_mcp.database.connection import fetch_all, get_connection  # noqa: E402
from inventory_mcp.errors import InventoryError  # noqa: E402


def main() -> int:
    try:
        with get_connection(read_only=True) as conn:
            print(f"Database: {get_db_path()}\n")

            print("Tables and row counts:")
            for t in fetch_all(conn, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
                n = fetch_all(conn, f"SELECT COUNT(*) AS n FROM {t['name']}")[0]["n"]
                print(f"  {t['name']:<10} {n} rows")

            print("\nCategories:")
            for c in queries.list_categories(conn):
                print(f"  {c['category']:<12} {c['product_count']} products")

            print("\nLow-stock products:")
            for p in queries.get_low_stock_products(conn, limit=50):
                print(f"  #{p['product_id']:<3} {p['product_name']:<32} stock {p['stock_quantity']:>3} (threshold {p['low_stock_threshold']})")

            totals = queries.get_sales_totals(conn, days=30)
            print(f"\nLast 30 days: {totals['total_sales']} sales, {totals['units_sold']} units, revenue ${totals['total_revenue']:,.2f}")
    except InventoryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
