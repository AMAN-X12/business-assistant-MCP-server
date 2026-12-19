"""Create and seed the database.

Usage (from the project root):
    python scripts/seed_db.py            # safe to run repeatedly
    python scripts/seed_db.py --reset    # wipe and recreate
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # so `inventory_mcp` can be imported

from inventory_mcp.database.seed import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
