# Business Inventory & Sales MCP Assistant

A natural-language assistant for a small business. It talks to a real MCP server
(FastMCP, official MCP Python SDK) that exposes inventory and sales tools backed by SQLite.

**Status:** database, MCP server and MCP client done (LLM assistant next). See `ARCHITECTURE.md` and `PHASES.md`.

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

    python mcp_server.py               # start the server by hand (a client normally starts it for you)

## MCP client

    python mcp_client.py list                          # discover tools: names, descriptions, parameters
    python mcp_client.py list --schema                 # ...plus full JSON input schemas
    python mcp_client.py call check_stock product_id=7
    python mcp_client.py call search_products query=mouse limit=3
    python mcp_client.py call get_sales_summary --json '{"start_date": "2026-12-01"}'
    python scripts/demo_client.py                      # full demo + checks (discovery, calls, errors)

Tools: `search_products`, `get_product_details`, `check_stock`, `get_low_stock_products`, `get_sales_summary`.
