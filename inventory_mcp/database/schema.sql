-- Business Inventory & Sales database schema.
-- Safe to run many times: every statement uses IF NOT EXISTS.

CREATE TABLE IF NOT EXISTS products (
    product_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    product_name        TEXT    NOT NULL UNIQUE CHECK (length(trim(product_name)) > 0),
    category            TEXT    NOT NULL CHECK (length(trim(category)) > 0),
    description         TEXT    NOT NULL DEFAULT '',
    price               REAL    NOT NULL CHECK (price >= 0),
    stock_quantity      INTEGER NOT NULL DEFAULT 0  CHECK (stock_quantity >= 0),
    low_stock_threshold INTEGER NOT NULL DEFAULT 10 CHECK (low_stock_threshold >= 0)
);

CREATE TABLE IF NOT EXISTS sales (
    sale_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id    INTEGER NOT NULL REFERENCES products (product_id),
    quantity_sold INTEGER NOT NULL CHECK (quantity_sold > 0),
    unit_price    REAL    NOT NULL CHECK (unit_price >= 0),
    total_amount  REAL    NOT NULL CHECK (total_amount >= 0),
    -- must be a real calendar date written exactly as YYYY-MM-DD. date() returns NULL for impossible
    -- dates and a CHECK that evaluates to NULL would PASS, hence the explicit IS NOT NULL.
    sale_date     TEXT    NOT NULL
                  CHECK (date(sale_date) IS NOT NULL AND date(sale_date) = sale_date),
    -- the stored total must always equal quantity * unit price (within rounding)
    CHECK (abs(total_amount - quantity_sold * unit_price) < 0.005)
);

CREATE INDEX IF NOT EXISTS idx_products_category ON products (category);
CREATE INDEX IF NOT EXISTS idx_sales_product_id  ON sales (product_id);
CREATE INDEX IF NOT EXISTS idx_sales_sale_date   ON sales (sale_date);
