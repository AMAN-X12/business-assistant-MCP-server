# Business Inventory & Sales MCP Assistant

A natural-language assistant for a small business. It talks to a real MCP server
(FastMCP, official MCP Python SDK) that exposes inventory and sales tools backed by SQLite.

**Status:** Phase 3 done (database + MCP server). See `ARCHITECTURE.md` and `PHASES.md`.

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

## MCP server

    python mcp_server.py               # start the server (stdio; normally a client starts it for you)
    python scripts/list_tools.py       # tool discovery
    python scripts/demo_client.py      # call every tool, including error cases

Tools: `search_products`, `get_product_details`, `check_stock`, `get_low_stock_products`, `get_sales_summary`.
