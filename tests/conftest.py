"""Shared fixtures and safety nets for the whole test suite.

SAFETY GUARANTEES (all automatic, nothing to remember in individual tests):
  0. The developer's own settings cannot change test results: a real GEMINI_API_KEY (needed for the assistant)
     is removed from the environment, so no test can ever reach the real Gemini API or use up quota, and
     LOG_LEVEL is pinned. (.env files are read when the project modules are imported, so this runs afterwards.)
  1. DB_PATH is pointed at a throw-away database for the whole run.
  2. Any MCPClient that starts the inventory server without an explicit DB_PATH is given that
     throw-away database, so no test can reach data/inventory.db by accident.
  3. At the end of the run the real database file (if it exists) must be byte-for-byte unchanged.
"""

import hashlib
import os
from pathlib import Path

import pytest

from inventory_mcp.config import get_db_path
from inventory_mcp.database.connection import get_connection
from inventory_mcp.database.seed import SCHEMA_FILE, initialize_database
from mcp_client import MCPClient

PRODUCTION_DB = get_db_path()   # resolved BEFORE the isolation below changes DB_PATH

INTEGRATION_FILES = {"test_mcp_tools.py", "test_mcp_client.py", "test_agent.py",
                     "test_server_startup.py", "test_agent_gemini_integration.py",
                     "test_scripts.py", "test_security.py"}


def coverage_env() -> dict[str, str]:
    """Variables that let coverage.py / pytest-cov also measure the server subprocess.

    The MCP SDK starts servers with a trimmed environment, so these must be forwarded explicitly.
    Empty (a no-op) unless the suite is run with --cov.
    """
    return {k: v for k, v in os.environ.items() if k.startswith(("COV_CORE", "COVERAGE"))}


def _sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


@pytest.fixture(scope="session", autouse=True)
def _protect_production_data(tmp_path_factory):
    before = _sha256(PRODUCTION_DB)
    safe_db = tmp_path_factory.mktemp("isolated") / "default_test.db"
    initialize_database(safe_db)

    managed = {"DB_PATH": str(safe_db), "LOG_LEVEL": "WARNING"}
    removed = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_MODEL", "GEMINI_TEMPERATURE")
    saved = {name: os.environ.get(name) for name in (*managed, *removed)}
    os.environ.update(managed)
    for name in removed:
        os.environ.pop(name, None)

    patcher = pytest.MonkeyPatch()
    original_init = MCPClient.__init__

    def init_with_safe_db(self, command=None, args=None, env=None, *rest, **kwargs):
        if args is None:  # default target = the inventory server
            # LOG_LEVEL is pinned too: the server process reads the developer's .env itself.
            env = {"DB_PATH": str(safe_db), "LOG_LEVEL": "WARNING", **(env or {})}  # explicit values from a test win
        env = {**coverage_env(), **(env or {})}
        original_init(self, command, args, env, *rest, **kwargs)

    patcher.setattr(MCPClient, "__init__", init_with_safe_db)
    yield safe_db
    patcher.undo()
    for name, value in saved.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    assert _sha256(PRODUCTION_DB) == before, f"TESTS MODIFIED THE PRODUCTION DATABASE ({PRODUCTION_DB})"


def pytest_collection_modifyitems(items):
    for item in items:
        if Path(str(item.fspath)).name in INTEGRATION_FILES:
            item.add_marker(pytest.mark.integration)


@pytest.fixture
def db_path(tmp_path):
    """A fresh database with the standard sample data (30 products, 150 sales) in a temp folder."""
    path = tmp_path / "test.db"
    initialize_database(path)
    return path


# ---------------------------------------------------------------------------------------
# A tiny database whose numbers can be checked by hand (see tests/test_known_data.py)
# ---------------------------------------------------------------------------------------
#   id, name,               category,      price,   stock, threshold
KNOWN_PRODUCTS = [
    (1, "Alpha Laptop",     "Laptops",     1000.00, 10, 5),   # well above threshold
    (2, "Beta Phone",       "Phones",       500.00,  5, 5),   # stock == threshold      -> LOW (boundary)
    (3, "Gamma Mouse",      "Accessories",   20.00,  6, 5),   # stock == threshold + 1  -> NOT low
    (4, "Delta Cable",      "Accessories",   10.00,  0, 0),   # 0 / 0                   -> out of stock
    (5, "Epsilon Dock",     "Accessories",  100.00,  1, 3),   # below threshold         -> LOW
    (6, "Alpha Laptop Pro", "Laptops",     2000.00,  4, 4),   # stock == threshold      -> LOW (boundary)
]
#   sale_id, product, qty, unit_price, total,   date
KNOWN_SALES = [
    (1, 1, 2, 1000.00, 2000.00, "2026-12-01"),
    (2, 2, 1,  500.00,  500.00, "2026-12-01"),
    (3, 3, 5,   20.00,  100.00, "2026-12-02"),
    (4, 3, 3,   20.00,   60.00, "2026-12-10"),
    (5, 1, 1, 1000.00, 1000.00, "2026-12-10"),
    (6, 4, 10,   9.99,   99.90, "2026-11-30"),   # sold at 9.99 although the catalog price is now 10.00
]


@pytest.fixture
def known_db(tmp_path):
    path = tmp_path / "known.db"
    with get_connection(path) as conn:
        conn.executescript(SCHEMA_FILE.read_text(encoding="utf-8"))
        conn.executemany("INSERT INTO products (product_id, product_name, category, price, stock_quantity, "
                         "low_stock_threshold) VALUES (?, ?, ?, ?, ?, ?)", KNOWN_PRODUCTS)
        conn.executemany("INSERT INTO sales (sale_id, product_id, quantity_sold, unit_price, total_amount, sale_date) "
                         "VALUES (?, ?, ?, ?, ?, ?)", KNOWN_SALES)
    return path
