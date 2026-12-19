# Business Inventory & Sales MCP Assistant

A natural-language assistant for a small business. It talks to a real MCP server
(FastMCP, official MCP Python SDK) that exposes inventory and sales tools backed by SQLite.

**Status:** Phase 2 done (database layer). See `ARCHITECTURE.md` and `PHASES.md`.

## Setup

    python3 -m venv .venv
    source .venv/bin/activate          # Windows: .venv\Scripts\activate
    pip install -r requirements-dev.txt
    cp .env.example .env               # Windows: copy .env.example .env

## Database

    python scripts/seed_db.py          # create + seed (safe to repeat)
    python scripts/seed_db.py --reset  # wipe and recreate
    python scripts/inspect_db.py       # overview
    python -m sqlite3 data/inventory.db "SELECT * FROM products LIMIT 5"

## Tests

    python -m pytest -v
