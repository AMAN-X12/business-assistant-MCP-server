# Business Inventory & Sales MCP Assistant

A natural-language assistant for a small business. It talks to a real MCP server
(FastMCP, official MCP Python SDK) that exposes inventory and sales tools backed by SQLite.

**Status:** database, MCP server, MCP client and Gemini-powered assistant are done. See `ARCHITECTURE.md` and `PHASES.md`.

## Setup

    python3 -m venv .venv
    source .venv/bin/activate          # Windows: .venv\Scripts\activate
    pip install -r requirements-dev.txt
    cp .env.example .env               # Windows: copy .env.example .env  -> then put your GEMINI_API_KEY in .env

## Database

    python scripts/seed_db.py          # create + seed (safe to repeat)
    python scripts/seed_db.py --reset  # wipe and recreate
    python scripts/inspect_db.py       # overview
    python -m sqlite3 data/inventory.db "SELECT * FROM products LIMIT 5"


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

## AI assistant (Gemini + MCP)

    python agent.py                          # interactive chat
    python agent.py "Which products have low stock?"
    python agent.py -v "How many laptops are available?"    # show every step
    python agent.py --list-models            # which Gemini models your key can use
    python scripts/offline_demo.py           # watch the loop with NO API key (scripted stand-in LLM)

Settings (in `.env`, never in code): `GEMINI_API_KEY`, `GEMINI_MODEL`.

## Tests

    python -m pytest                          # everything (~2 min: many tests start a real server)
    python -m pytest -m "not integration"     # fast subset, no server subprocess (~13 s)
    python -m pytest --cov                    # with coverage (also measures the server subprocess)
    python -m pytest tests/test_known_data.py # one area

Tests never touch `data/inventory.db`: `tests/conftest.py` redirects every database access to temporary
databases and fails the run if the real file changes. No test calls the real Gemini API (it is mocked).
See `tests/README.md` for what each file verifies.
