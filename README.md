# Business Inventory & Sales MCP Assistant

A natural-language assistant for a small business. It talks to a real MCP server
(FastMCP, official MCP Python SDK) that exposes inventory and sales tools backed by SQLite.

**Status:** Phase 1 (design). See `ARCHITECTURE.md` for the full design and `PHASES.md` for progress.

Setup (will work from Phase 2 onward):

    python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
    pip install -r requirements-dev.txt
    cp .env.example .env    # then add your API key
