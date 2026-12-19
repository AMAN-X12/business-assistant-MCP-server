"""Create the database tables and insert sample data.

Repeatable by design (idempotent):
  * Tables use CREATE TABLE IF NOT EXISTS.
  * Every sample row has a FIXED id, and is inserted with INSERT OR IGNORE,
    so running this again never creates duplicates and never overwrites
    stock levels you have changed.
  * Sample sales are generated with a fixed random seed, so the same ids
    always describe the same sale.

Use `reset=True` (or --reset) to delete everything and start fresh.
"""

import argparse
import random
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

from inventory_mcp.config import get_db_path
from inventory_mcp.database.connection import fetch_one, get_connection
from inventory_mcp.errors import DatabaseError, InventoryError

SCHEMA_FILE = Path(__file__).with_name("schema.sql")

# (product_id, name, category, description, price, stock_quantity, low_stock_threshold)
SAMPLE_PRODUCTS = [
    (1, "Dell XPS 13 Laptop", "Laptops", "13.3-inch ultrabook, Intel Core i7, 16GB RAM, 512GB SSD", 1199.99, 14, 5),
    (2, "Lenovo ThinkPad E14", "Laptops", "14-inch business laptop, Ryzen 5, 16GB RAM, 512GB SSD", 749.00, 22, 6),
    (3, "Apple MacBook Air 13-inch", "Laptops", "M2 chip, 8GB RAM, 256GB SSD, 18-hour battery", 1099.00, 3, 5),
    (4, "HP Pavilion 15 Laptop", "Laptops", "15.6-inch everyday laptop, Core i5, 8GB RAM, 512GB SSD", 649.50, 9, 5),
    (5, "Samsung Galaxy S24", "Smartphones", "6.2-inch AMOLED smartphone, 256GB, 5G", 799.99, 18, 8),
    (6, "Apple iPhone 15", "Smartphones", "6.1-inch smartphone, 128GB, USB-C", 799.00, 6, 8),
    (7, "Google Pixel 8", "Smartphones", "6.2-inch smartphone with advanced AI camera, 128GB", 699.00, 0, 5),
    (8, "Xiaomi Redmi Note 13", "Smartphones", "6.67-inch budget smartphone, 128GB, 108MP camera", 249.99, 40, 10),
    (9, "Apple iPad 10th Gen", "Tablets", "10.9-inch tablet, 64GB, Wi-Fi", 449.00, 12, 5),
    (10, "Samsung Galaxy Tab A9", "Tablets", "8.7-inch Android tablet, 64GB, Wi-Fi", 229.99, 16, 6),
    (11, "Logitech MX Master 3S Mouse", "Accessories", "Ergonomic wireless mouse with quiet clicks", 99.99, 35, 10),
    (12, "Logitech M185 Wireless Mouse", "Accessories", "Compact wireless mouse with USB receiver", 14.99, 4, 15),
    (13, "Mechanical Keyboard K2", "Accessories", "Bluetooth mechanical keyboard, backlit, hot-swappable", 89.00, 20, 8),
    (14, "USB-C Charging Cable 2m", "Accessories", "Braided USB-C to USB-C cable, 60W", 12.99, 120, 40),
    (15, "65W USB-C Fast Charger", "Accessories", "GaN wall charger for laptops and phones", 34.99, 8, 15),
    (16, "Laptop Sleeve 15-inch", "Accessories", "Water-resistant padded laptop sleeve", 24.99, 27, 10),
    (17, "Webcam HD 1080p", "Accessories", "USB webcam with built-in microphone", 49.99, 0, 8),
    (18, "Sony WH-1000XM5 Headphones", "Audio", "Wireless noise-cancelling over-ear headphones", 349.99, 11, 5),
    (19, "Apple AirPods Pro 2", "Audio", "Wireless earbuds with active noise cancellation", 249.00, 7, 8),
    (20, "JBL Flip 6 Bluetooth Speaker", "Audio", "Portable waterproof Bluetooth speaker", 129.95, 19, 6),
    (21, "Wired Earbuds 3.5mm", "Audio", "Budget in-ear earbuds with microphone", 9.99, 60, 20),
    (22, "Samsung T7 Portable SSD 1TB", "Storage", "Fast external solid-state drive, USB 3.2", 109.99, 25, 8),
    (23, "SanDisk Ultra 128GB USB Drive", "Storage", "USB 3.0 flash drive", 15.99, 70, 25),
    (24, "WD Elements 2TB External HDD", "Storage", "Portable 2TB hard drive for backups", 74.99, 5, 6),
    (25, "SanDisk 256GB microSD Card", "Storage", "microSDXC card for phones, cameras and tablets", 29.99, 33, 12),
    (26, "TP-Link Archer AX55 Router", "Networking", "Dual-band Wi-Fi 6 router", 119.99, 13, 5),
    (27, "TP-Link 8-Port Gigabit Switch", "Networking", "Unmanaged desktop network switch", 24.99, 17, 6),
    (28, "Netgear Wi-Fi Extender", "Networking", "Dual-band wall-plug Wi-Fi range extender", 59.99, 2, 6),
    (29, "Dell 24-inch Monitor", "Monitors", "24-inch Full HD IPS monitor, HDMI", 159.99, 10, 4),
    (30, "LG 27-inch 4K Monitor", "Monitors", "27-inch 4K UHD IPS monitor, USB-C", 379.99, 6, 4),
]

SAMPLE_SALES_COUNT = 150
SAMPLE_SALES_DAYS = 60
RANDOM_SEED = 42


def build_sample_sales(today: date | None = None) -> list[tuple]:
    """Generate deterministic sales: (sale_id, product_id, qty, unit_price, total, date)."""
    today = today or date.today()
    rng = random.Random(RANDOM_SEED)
    # Cheaper products sell more often than expensive ones.
    weights = [1 / (p[4] ** 0.5) for p in SAMPLE_PRODUCTS]

    raw = []
    for _ in range(SAMPLE_SALES_COUNT):
        product = rng.choices(SAMPLE_PRODUCTS, weights=weights)[0]
        price = product[4]
        max_qty = 6 if price < 30 else 3 if price < 150 else 2
        quantity = rng.randint(1, max_qty)
        sale_date = today - timedelta(days=rng.randint(0, SAMPLE_SALES_DAYS - 1))
        raw.append((product[0], quantity, price, round(quantity * price, 2), sale_date.isoformat()))

    raw.sort(key=lambda r: r[4])  # oldest first, so sale ids grow with time
    return [(i, *row) for i, row in enumerate(raw, start=1)]


def _count(conn: sqlite3.Connection, table: str) -> int:
    return fetch_one(conn, f"SELECT COUNT(*) AS n FROM {table}")["n"]  # table is a fixed string, not user input


def initialize_database(db_path: str | Path | None = None, reset: bool = False) -> dict:
    """Create tables and insert sample data. Returns a summary of what happened."""
    path = Path(db_path) if db_path else get_db_path()
    try:
        schema_sql = SCHEMA_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        raise DatabaseError(f"Cannot read schema file {SCHEMA_FILE}: {exc}") from exc

    with get_connection(path) as conn:
        if reset:
            conn.executescript("DROP TABLE IF EXISTS sales; DROP TABLE IF EXISTS products;")
        conn.executescript(schema_sql)

        products_before, sales_before = _count(conn, "products"), _count(conn, "sales")
        conn.executemany(
            "INSERT OR IGNORE INTO products (product_id, product_name, category, description, price, "
            "stock_quantity, low_stock_threshold) VALUES (?, ?, ?, ?, ?, ?, ?)",
            SAMPLE_PRODUCTS,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO sales (sale_id, product_id, quantity_sold, unit_price, total_amount, sale_date) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            build_sample_sales(),
        )
        products_after, sales_after = _count(conn, "products"), _count(conn, "sales")

    return {
        "db_path": str(path),
        "reset": reset,
        "products_added": products_after - products_before,
        "sales_added": sales_after - sales_before,
        "total_products": products_after,
        "total_sales": sales_after,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create and seed the inventory database.")
    parser.add_argument("--reset", action="store_true", help="drop all tables first (deletes ALL data)")
    parser.add_argument("--db-path", help="database file (default: DB_PATH from .env or data/inventory.db)")
    args = parser.parse_args(argv)

    try:
        summary = initialize_database(args.db_path, reset=args.reset)
    except InventoryError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"Database: {summary['db_path']}")
    print(f"Products added: {summary['products_added']} (total {summary['total_products']})")
    print(f"Sales added:    {summary['sales_added']} (total {summary['total_sales']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
