import pytest

from inventory_mcp.database.seed import initialize_database


@pytest.fixture
def db_path(tmp_path):
    """A fresh, seeded database in a temporary folder (never touches data/inventory.db)."""
    path = tmp_path / "test.db"
    initialize_database(path)
    return path
