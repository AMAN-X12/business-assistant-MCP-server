# Business Inventory & Sales MCP Assistant

A natural-language assistant for a small electronics business. You ask questions such as *"Which products have low stock?"*; a Gemini model decides which tools to call; the tools run on a **real MCP server** that reads a SQLite database; the real results go back to the model, which writes the answer.

Built with Python, the official **MCP Python SDK** (FastMCP server + stdio client), **SQLite**, the **Google Gen AI SDK** (Gemini) and **pytest**.

> **Verification status, in short.** The MCP server, MCP client, database layer and agent loop are covered by 385 automated tests (all passing). The Gemini API itself was **never called live** during development (no API key was available to the development environment): every LLM interaction in the tests uses a mock. See [Verification status](#verification-status) before relying on any claim about real Gemini behavior.

## Contents

1. [Overview](#1-overview) · 2. [Problem statement](#2-problem-statement) · 3. [Features](#3-features) · 4. [Technology stack](#4-technology-stack) · 5. [System architecture](#5-system-architecture) · 6. [MCP architecture explained](#6-mcp-architecture-explained) · 7. [Database schema](#7-database-schema) · 8. [MCP tools](#8-available-mcp-tools) · 9. [Installation](#9-installation) · 10. [Environment variables](#10-environment-variable-configuration) · 11. [Start the MCP server](#11-how-to-start-the-mcp-server) · 12. [Start the AI assistant](#12-how-to-start-the-ai-assistant) · 13. [Sample questions](#13-sample-questions-and-expected-responses) · 14. [Tests](#14-running-the-automated-tests) · 15. [Errors & security](#15-error-handling-and-security) · 16. [Future work](#16-future-improvements) · [Verification status](#verification-status) · [AI usage disclosure](#ai-usage-disclosure)

---

## 1. Overview

The project has three cooperating parts, each in its own process or module:

| Part | File | Role |
|---|---|---|
| MCP **server** | `mcp_server.py` | Exposes 5 read-only inventory/sales tools over MCP (FastMCP). The only code that touches the database at run time. |
| MCP **client** | `mcp_client.py` | Starts the server, discovers its tools dynamically, calls them, handles connection failures. Also a small CLI. |
| AI **assistant** | `agent.py` | Gives the discovered tools to Gemini, runs the question → tool call → result → answer loop, provides the chat CLI. |

The assistant **cannot read the database directly**: it has no database code, and an automated test checks that `agent.py` and `mcp_client.py` do not import `sqlite3` or any server module.

## 2. Problem statement

Small businesses keep stock and sales data in a database, but answering everyday questions ("what is running low?", "what sold best?") needs SQL knowledge or a custom report. A language model could answer these in plain English, but a model asked about inventory **from its own knowledge will invent plausible numbers**.

This project demonstrates a safer pattern: the model never answers inventory questions from memory. It must call typed, validated, read-only tools through the Model Context Protocol, and it only sees what those tools return. When data is missing or a tool fails, the failure itself is passed to the model so it can say so instead of guessing.

## 3. Features

Everything listed here is implemented and covered by automated tests.

- **Five MCP tools:** search products, product details, stock check (by ID or name), low-stock list (per-product thresholds), sales summary (totals, grouped by product, optional date range).
- **Real MCP implementation:** FastMCP server, official SDK client over stdio, JSON-RPC protocol, tool discovery with generated JSON schemas.
- **Dynamic tool discovery:** the client and agent hard-code no tool names; a test points the same client at an unrelated server and it discovers that server's tools instead.
- **Gemini tool-calling agent:** multi-step tool use (up to 6 rounds, 5 calls per round), follow-up questions with short conversation memory, `-v` mode that prints every step.
- **Validation and error handling at three layers** (Pydantic schemas on the server, service-layer checks, client-side argument checks) with safe error messages.
- **Read-only database access:** the server opens SQLite in read-only mode and uses only parameterized SQL.
- **Repeatable sample data:** `python scripts/seed_db.py` creates 30 products and 150 sales without ever duplicating rows.
- **Command-line tools:** `mcp_client.py list|call`, `agent.py` chat, `scripts/inspect_db.py`, `scripts/demo_client.py`, `scripts/offline_demo.py` (agent loop without an API key).
- **Honest, complete results:** list tools report `total_matches` / `total_low_stock` and a `truncated` flag, so a model is told when it has only a partial list instead of silently totalling too few rows.
- **Test suite:** 385 tests, 96 % statement coverage (measured including the server subprocess), isolated from real data and from the developer's own `.env`; run on Python 3.11, 3.12 and 3.13.

Not implemented: see [Future improvements](#16-future-improvements).

## 4. Technology stack

| Area | Choice | Version used in development |
|---|---|---|
| Language | Python | **3.11 or newer** (tested: 3.11.18, 3.12.3, 3.13.18; 3.10 is not supported because `google-genai` requires 3.11+) |
| MCP server | `mcp.server.fastmcp.FastMCP` from the official MCP Python SDK | `mcp` 1.30.0 (`>=1.30,<2` in requirements) |
| MCP client | `mcp.ClientSession`, `stdio_client` (same SDK) | 1.30.0 |
| Transport | stdio (client launches server as a subprocess) | — |
| Database | SQLite via the standard-library `sqlite3` | bundled with Python |
| LLM | Google Gemini via the `google-genai` SDK | 3.12.0 |
| Validation / schemas | Pydantic (installed with the MCP SDK) | 2.14.4 |
| Config | `python-dotenv` + environment variables | 1.2.4 |
| Tests | pytest, pytest-asyncio, pytest-timeout, pytest-cov | 9.2.0 / 1.5.0 / 2.4.0 / 7.1.0 |

Deliberately not used: ORMs, web frameworks, LangChain-style agent frameworks, vector databases, Docker.

## 5. System architecture

```
 User (terminal)
      │  "Which products have low stock?"
      ▼
┌─────────────────────────────────────────────────────────────────────┐
│ agent.py  (AI assistant process)                                    │
│                                                                     │
│   InventoryAgent ──── question + tool declarations ───►  Gemini API │
│        │          ◄─── function call(s) / final text ────  (HTTPS)  │
│        │ run each requested tool                                    │
│        ▼                                                            │
│   mcp_client.py  (MCPClient: discovery, validation, calls)          │
└────────┬────────────────────────────────────────────────────────────┘
         │  MCP = JSON-RPC 2.0 over stdio (client starts the server)
┌────────▼────────────────────────────────────────────────────────────┐
│ mcp_server.py  (FastMCP server process)                             │
│   tools ──► services ──► database layer ──► data/inventory.db       │
│   (thin)    (logic)      (read-only SQLite, parameterized SQL)      │
└─────────────────────────────────────────────────────────────────────┘
```

Layers on the server side only talk downwards: **tools** (MCP-aware, thin) → **services** (validation, business rules, no MCP code) → **database** (SQL). More detail, sequence diagrams and a module-by-module map are in **[docs/architecture.md](docs/architecture.md)**; the reasoning behind each major choice is in **[docs/technical-decisions.md](docs/technical-decisions.md)**.

### Project layout

```
.
├── mcp_server.py            # FastMCP server: registers the 5 tools, runs over stdio
├── mcp_client.py            # MCP client library + CLI (list / call)
├── agent.py                 # Gemini agent loop + chat CLI
├── inventory_mcp/
│   ├── config.py            # DB path from env
│   ├── errors.py            # project exceptions
│   ├── validation.py        # input checks
│   ├── database/            # schema.sql, connection.py, queries.py, seed.py
│   └── server/              # schemas.py (tool output models), services/ (business logic)
├── scripts/                 # seed_db.py, inspect_db.py, demo_client.py, offline_demo.py
├── tests/                   # 385 tests (+ tests/README.md: requirement → test map)
├── docs/                    # architecture.md, technical-decisions.md
└── .env.example  requirements.txt  requirements-dev.txt  pytest.ini
```

## 6. MCP architecture explained

The **Model Context Protocol (MCP)** is an open protocol that lets an AI application discover and use *tools* offered by separate programs, in a uniform way. Three roles are involved:

- **MCP server** – a program that offers capabilities. Here: `mcp_server.py`, offering five tools.
- **MCP client** – the connection manager inside the AI application, speaking to exactly one server. Here: `MCPClient` in `mcp_client.py`.
- **Host / AI application** – the program that talks to the user and the LLM. Here: `agent.py`.

How they interact in this project:

1. **Start-up.** The client launches `python mcp_server.py` as a child process. Messages are JSON-RPC 2.0 lines on the child's stdin/stdout (the *stdio transport*). The server therefore never prints anything else to stdout; logs go to stderr.
2. **Handshake.** The client sends `initialize`; the server answers with its name and capabilities.
3. **Discovery.** The client sends `tools/list`. For each tool the server returns a **name, description, JSON input schema, and output schema** (FastMCP generates these from the Python type hints and docstrings).
4. **Calling.** When needed, the client sends `tools/call` with a tool name and arguments. The server validates the arguments, runs the tool and answers with structured content, or with `isError: true` and a message.
5. **Shutdown.** Closing the client's `async with` block closes the session and stops the server process.

**The LLM never speaks MCP.** Gemini only does *function calling*: it receives tool declarations (converted from the discovered MCP schemas) and replies "please call tool X with arguments Y". The agent executes that request through the MCP client and sends the result back. MCP is the standard layer between *the application* and *the tools*; function calling is the layer between *the model* and *the application*.

## 7. Database schema

SQLite file `data/inventory.db` (created by the seed script, git-ignored). Full DDL: [`inventory_mcp/database/schema.sql`](inventory_mcp/database/schema.sql).

```sql
products (
  product_id          INTEGER PRIMARY KEY AUTOINCREMENT,
  product_name        TEXT    NOT NULL UNIQUE,
  category            TEXT    NOT NULL,
  description         TEXT    NOT NULL DEFAULT '',
  price               REAL    NOT NULL CHECK (price >= 0),
  stock_quantity      INTEGER NOT NULL DEFAULT 0  CHECK (stock_quantity >= 0),
  low_stock_threshold INTEGER NOT NULL DEFAULT 10 CHECK (low_stock_threshold >= 0)
)

sales (
  sale_id       INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id    INTEGER NOT NULL REFERENCES products (product_id),
  quantity_sold INTEGER NOT NULL CHECK (quantity_sold > 0),
  unit_price    REAL    NOT NULL CHECK (unit_price >= 0),
  total_amount  REAL    NOT NULL CHECK (total_amount >= 0),
  sale_date     TEXT    NOT NULL CHECK (date(sale_date) IS NOT NULL AND date(sale_date) = sale_date),  -- real YYYY-MM-DD date
  CHECK (abs(total_amount - quantity_sold * unit_price) < 0.005)
)
-- indexes: products(category), sales(product_id), sales(sale_date)
```

```
products 1 ───────< * sales        (sales.product_id → products.product_id, foreign keys ON)
```

- **Low stock** means `stock_quantity <= low_stock_threshold`, using each product's own threshold.
- `unit_price` is stored on every sale, so past revenue stays correct if a price changes (a test verifies this).
- **Sample data:** 30 electronics products in 8 categories (9 are currently low on stock, 2 out of stock) and 150 generated sales over 60 days with a fixed random seed. **Sale dates are generated relative to the day you first run the seed script**, so "sales in the last 7 days" depends on when you seeded; all-time totals do not.
- The seed script is idempotent: fixed IDs + `INSERT OR IGNORE`. Running it again adds nothing and keeps your changes; `--reset` rebuilds from scratch (needed if you created a database with an earlier version of `schema.sql`: tables are not migrated).
- The `sale_date` check must say `IS NOT NULL` explicitly: SQLite's `date()` returns NULL for impossible dates such as `2026-13-45`, and a `CHECK` that evaluates to NULL *passes*.

## 8. Available MCP tools

All five tools are read-only (declared with `readOnlyHint`), validate their inputs, and return structured results described by an output schema.

| Tool | Inputs | Returns | Notes |
|---|---|---|---|
| `search_products` | `query` (1–100 chars), `category` (optional, exact, case-insensitive), `limit` (1–50, default 10) | `count`, `total_matches`, `truncated`, `products[]` (id, name, category, price, stock) | Partial, case-insensitive match on **name or category** (case-insensitivity is ASCII only). No match → `count: 0`, not an error. `truncated: true` means the list is partial. |
| `get_product_details` | `product_id` (integer ≥ 1) | all product fields, `stock_status`, `total_units_sold`, `total_revenue`, `last_sale_date` | Unknown ID → error result. |
| `check_stock` | exactly one of `product_id` or `product_name` | `stock_quantity`, `in_stock`, `low_stock_threshold`, `stock_status` | Exact name wins; otherwise a unique partial name; several matches → error listing candidates with their IDs. |
| `get_low_stock_products` | none | `count`, `total_low_stock`, `truncated`, `products[]` (name, category, stock, threshold, status), most urgent first | `stock_status` is `out_of_stock` (0 units) or `low_stock`. At most 100 are returned; `truncated` says if more exist. |
| `get_sales_summary` | `start_date`, `end_date` (optional, `YYYY-MM-DD`, inclusive) | `total_revenue`, `total_units_sold`, `total_transactions`, `products_sold`, `sales_by_product[]` (highest revenue first) | No dates = all recorded sales. A period without sales returns zeros, not an error. |

See the tools exactly as a client discovers them (descriptions, parameter types, ranges):

```bash
python mcp_client.py list            # add --schema for the full JSON schemas
```

## 9. Installation

Requires **Python 3.11 or newer** (tested on 3.11, 3.12 and 3.13; `pip` will refuse to install the dependencies on 3.10) and, for the assistant, a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey).

```bash
git clone https://github.com/AMAN-X12/business-assistant-MCP-server.git
cd business-assistant-MCP-server

python3 -m venv .venv
source .venv/bin/activate              # Windows (PowerShell): .venv\Scripts\Activate.ps1

pip install -r requirements-dev.txt    # runtime + test dependencies (use requirements.txt for runtime only)

cp .env.example .env                   # Windows: copy .env.example .env
# edit .env and set GEMINI_API_KEY

python scripts/seed_db.py              # creates data/inventory.db with sample data
python scripts/inspect_db.py           # optional: print an overview of the database
```

> Tested on Linux only. The Windows/macOS commands above are standard but were **not** run.

## 10. Environment variable configuration

Settings live in `.env` (copy of `.env.example`; `.env` is git-ignored) or in the real environment, which takes priority. **Never put keys in code or commit `.env`.**

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `GEMINI_API_KEY` | for the assistant | — | Gemini API key. `GOOGLE_API_KEY` is accepted as a fallback. The placeholder `your-key-here` is treated as unset. |
| `GEMINI_MODEL` | no | `gemini-flash-latest` | Model id. Run `python agent.py --list-models` to see what your key can use. Override once with `--model`. |
| `GEMINI_TEMPERATURE` | no | model default | Optional float. |
| `DB_PATH` | no | `data/inventory.db` | SQLite file (relative paths are relative to the project root). |
| `LOG_LEVEL` | no | `WARNING` | Server log verbosity on stderr (`INFO` shows each request). An invalid value is ignored with a warning, never a crash. |

> The default model alias `gemini-flash-latest` and the `--list-models` command were written from Google's documentation but **not tested against the live API**. If the alias is rejected, set `GEMINI_MODEL` to an exact id from `--list-models`.

## 11. How to start the MCP server

```bash
python mcp_server.py
```

The server speaks MCP over stdin/stdout and waits silently for a client; that is normal. You rarely start it by hand, because the client and the assistant launch it automatically. To see it working, use the client in another terminal:

```bash
python mcp_client.py list                                  # discover tools
python mcp_client.py call check_stock product_id=7         # call one
python mcp_client.py call search_products query=mouse limit=3
python mcp_client.py call get_sales_summary --json '{"start_date": "2026-12-01"}'
python scripts/demo_client.py                              # discovery + calls + error cases, with pass/fail checks
```

Client exit codes: `0` success, `1` client/connection problem, `2` the tool reported an error.

## 12. How to start the AI assistant

```bash
python agent.py                                   # interactive chat
python agent.py "Which products have low stock?"  # one question, then exit
python agent.py -v "How many laptops are available?"   # also print every step
python agent.py --list-models                     # models your API key can use
```

Inside the chat: `/tools` (list discovered tools), `/verbose` (toggle step logs), `/clear` (forget the conversation), `/exit`.

Every answer ends with the tools that produced it, for example `[tools used: get_low_stock_products]`. If a model answers **without** calling any tool, the footer says *"no tools were used - this answer did not come from the database"*, so unsupported answers are visible.

**Try the agent loop without an API key:**

```bash
python scripts/offline_demo.py
```

This runs the real agent, real MCP client, real server and real database, but replaces Gemini with a small **rule-based stand-in** that picks tools by keyword and writes answers only from the tool results it is handed. It shows the lifecycle and logs; it does not show how Gemini behaves.

## 13. Sample questions and expected responses

How to read this section:

- **Tool calls and tool results are real**, captured from `python mcp_client.py call ...` on a freshly seeded database.
- **"Expected answer" is illustrative**: written by hand from those real results to show what a correct answer looks like. Real Gemini output was not captured, and its wording will differ.
- Product and all-time figures are fixed by the seed data. Date-dependent figures depend on the day you seeded (see §7).

**1. "How many laptops are available?"**
Expected tool call: `search_products {"query": "laptops"}` → 4 laptops with stock 22 (Lenovo ThinkPad E14), 14 (Dell XPS 13), 9 (HP Pavilion 15), 3 (Apple MacBook Air 13-inch).
Expected answer: *48 laptops are in stock across 4 models: ThinkPad E14 (22), XPS 13 (14), Pavilion 15 (9), MacBook Air (3).*

**2. "Which products have low stock?"**
Expected tool call: `get_low_stock_products {}` → 9 products.
Expected answer: *9 products are at or below their threshold. Out of stock: Google Pixel 8 and Webcam HD 1080p. Low: Netgear Wi-Fi Extender (2 of 6), MacBook Air (3 of 5), Logitech M185 Mouse (4 of 15), WD Elements 2TB (5 of 6), iPhone 15 (6 of 8), AirPods Pro 2 (7 of 8), 65W USB-C Charger (8 of 15).*

**3. "What were our total sales today?"**
Expected tool call: `get_sales_summary {"start_date": "<today>", "end_date": "<today>"}`. On the day the sample data was seeded the real result was 3 sales, 6 units, **$248.95** (Laptop Sleeve ×4 $99.96, Mechanical Keyboard K2 ×1 $89.00, Netgear Wi-Fi Extender ×1 $59.99).
Expected answer on that day: *$248.95 from 3 sales (6 units).* On later days the sample data usually has no sales for "today", and the correct answer is then: *no sales are recorded for today.*

**4. "Show me the details of product ID 2."**
Expected tool call: `get_product_details {"product_id": 2}`.
Expected answer: *Lenovo ThinkPad E14 (Laptops): $749.00, 22 in stock (threshold 6, so well stocked). 14-inch business laptop, Ryzen 5, 16GB RAM, 512GB SSD. No units sold in the sample data.*

**5. "Which product generated the highest revenue?"**
Expected tool call: `get_sales_summary {}` (all time) → $33,203.59 total, 399 units, 150 sales, 27 products sold.
Expected answer: *Apple MacBook Air 13-inch: $4,396.00 from 4 units, ahead of Apple iPhone 15 ($3,995.00) and Dell XPS 13 ($3,599.97).*

**Failure cases** (tool results real):

| Question | Tool result | Correct behavior |
|---|---|---|
| "Details of product 9999" | error: `No product found with product_id 9999.` | Say the product does not exist; give no data. |
| "Stock of the logitech mouse" | error: `'logitech' matches several products: Logitech M185 Wireless Mouse (product_id 12); Logitech MX Master 3S Mouse (product_id 11). Call check_stock again with a product_id.` | Retry with an ID, or ask which one. |
| "What is our profit margin?" | no tool provides cost data | Say this information is not available (expected from the system prompt; **not verified with live Gemini**). |

Automated tests verify that tool errors reach the model unchanged and that the agent never fabricates a tool result; they cannot verify that a real model words its answer honestly.

## 14. Running the automated tests

```bash
python -m pytest                          # everything: 385 tests, roughly 2-4 minutes
python -m pytest -m "not integration"     # 243 fast tests that start no server, ~15-35 s
python -m pytest --cov                    # with coverage (includes the server subprocess)
python -m pytest tests/test_known_data.py # one area
```

Result of the last full run: **385 passed, 0 failed, 96 % coverage** (1205 statements, 49 not covered, mostly OS-level failures that are hard to simulate). The same 385 tests also passed on Python 3.11 and 3.13 (Linux).

| Area | Files |
|---|---|
| Server starts, raw protocol, clean stdout/shutdown | `test_server_startup.py` |
| Tool discovery and tool calls through a real session | `test_mcp_tools.py`, `test_mcp_client.py` |
| Correctness against a tiny database with **hand-calculated** expected values (search, stock, thresholds, revenue, date filters) | `test_known_data.py` |
| Invalid inputs at every layer, SQL-injection attempts | `test_input_validation.py` |
| Database, constraints, seeding repeatability, odd paths, corrupt files | `test_database.py`, `test_services.py` |
| Secrets: API key never reaches the server process or any output | `test_security.py` |
| Demo/tooling scripts run end to end | `test_scripts.py` |
| Agent loop, CLI, Gemini adapter, failure handling (Gemini mocked) | `test_agent.py`, `test_agent_cli.py`, `test_agent_gemini_integration.py`, `test_gemini_backend.py` |

Safety: tests use temporary databases only. `tests/conftest.py` redirects every database access and **fails the run if `data/inventory.db` changes**. It also removes any real `GEMINI_API_KEY` from the test environment and pins `LOG_LEVEL`, so your own `.env` cannot change test results and no test can reach the real Gemini API or use your quota. A requirement-to-test map is in [`tests/README.md`](tests/README.md).

## 15. Error handling and security

**Error handling**

| Situation | Behavior |
|---|---|
| Bad tool arguments (wrong type, out of range, bad date, `true` for an integer) | Rejected by the server's schema and service checks with a readable message; the client also rejects obvious mistakes before sending. |
| Unknown product, ambiguous name | Tool error result naming the problem (and the candidates). |
| Database missing or failing | Generic message ("database is currently unavailable"); details only in the server's stderr log. The server still starts. |
| Unexpected server exception | Logged to stderr; the client sees a generic message, never a traceback. |
| MCP server cannot start / hangs / dies | `ServerConnectionError` after timeouts (15 s connect, 30 s per call); the agent reconnects once and retries, otherwise reports the problem. **The model is never called when no tools are available.** |
| Gemini auth/model errors (401, 403, 404, 400-key) | Clear message, no retry. |
| Gemini rate limit, 5xx, network failure | Retried (3 attempts, 2 s then 4 s backoff), then a clear message. |
| Empty/blocked model reply | Clear error instead of an invented answer. |
| Runaway tool loops | Stopped after 6 rounds (5 tool calls per round). |

**Security**

- No credentials in code; `.env` (and `.env.*`) is git-ignored; the key is read from the environment and not logged or printed (a test runs the assistant verbosely with a known key and checks it appears nowhere in output). A test scans the source for key-like strings.
- **Least privilege:** the API key stays in the assistant process. The MCP server process does not receive it: the SDK starts the server with a trimmed environment, only `DB_PATH`/`LOG_LEVEL` are forwarded, and the server's own `.env` loader reads only those two keys (both facts are tested).
- Tools are **read-only**; the server opens SQLite in read-only mode (a test verifies the database file is byte-identical after all tools run). There is no tool that writes, and no raw-SQL tool.
- All SQL uses `?` parameters; `%`/`_` in searches are escaped; dates must match a strict pattern. Tests run injection strings against every text parameter.
- Error messages are checked not to contain file paths, SQL or tracebacks.

**Known limitations (be aware)**

- **Data leaves the machine.** Your question and the tool results (inventory/sales data) are sent to Google's Gemini API. Do not use real confidential data without checking your obligations.
- **No authentication or multi-user support.** stdio means one local client per server process; this is a local tool, not a deployed service.
- **Prompt injection via data is not mitigated.** Text stored in the database (e.g. product descriptions) is returned to the model; hostile text there could influence answers. Impact is limited to wrong answers because tools are read-only.
- **Tools are synchronous.** A very slow database query would block the (single-client) server until it finishes; the client then reports a timeout. Not an issue for the sample data.
- **Sample data is static.** Sales rows do not change `stock_quantity`; there is no write path.
- **LLM honesty is not guaranteed.** The system prompt forbids guessing, and tool results are the model's only data source, but a model can still misread results or add numbers wrongly. Use the `[tools used: ...]` footer and `-v` logs to verify answers.

## 16. Future improvements

Not implemented; listed as ideas:

- **Write tools** (record a sale, restock) with explicit confirmation, transactions and audit logging. The server is read-only today by design.
- More read tools: list categories, inventory-value summary, top sellers over a period, sales trend.
- Normalize the schema (a `categories` table, a `sale_items` table for multi-product orders, suppliers) and store money as integer cents instead of `REAL`.
- Pagination for large result sets; richer search (description text, price range, ranking).
- Streamable HTTP transport with authentication, so the server can be shared.
- Support other LLM providers behind the existing backend interface; stream answers.
- A live-LLM evaluation set (question → expected tool calls) run separately from the mocked unit tests.
- Continuous integration (a GitHub Actions workflow running the fast test subset), Windows/macOS testing, a Docker image.
- Persistent conversation history.

## Verification status

| Claim | Status |
|---|---|
| Server starts, advertises 5 tools, answers calls over stdio | ✅ automated tests + manual runs (Linux; Python 3.11, 3.12, 3.13) |
| Client discovers tools dynamically, handles failures, cleans up processes | ✅ automated tests |
| Database schema, seeding repeatability, query correctness | ✅ automated tests, including hand-calculated expected values |
| Agent loop passes real tool results (and real tool errors) to the model | ✅ automated tests with a mocked Gemini |
| Install steps from a clean checkout (venv, pip, seed, run demos, tests) | ✅ re-run from a fresh copy of the repository on Linux |
| **Real Gemini API calls** (default model alias, `--list-models`, function-call format, answer quality, honesty) | ⚠️ **not tested**: no API key was available; only mocks were used |
| Windows / macOS | ⚠️ not tested |
| Python 3.10 | ❌ not supported (`google-genai` needs 3.11+) |
| Concurrency, large databases, performance | ⚠️ not tested |

## AI usage disclosure

This project was developed with substantial help from an AI assistant (**Claude, made by Anthropic**), used through a chat interface that could write and run code in a sandbox. In practice:

- **Implementation assistance:** the AI wrote the large majority of the source code and tests, working step by step from requirements supplied by the repository owner (architecture first, then database, server, client, agent and tests).
- **Debugging and review:** the AI ran the code and tests in its sandbox and fixed the problems it found, for example a server input-validation gap (booleans accepted as integers), timing flaws in its own tests, and an inaccurate coverage measurement. A later review pass by the AI (static analysis, targeted probing, clean-environment runs on three Python versions) found and fixed further real problems: silently truncated search results, a crash on an invalid `LOG_LEVEL`, the API key being loaded into the server process, a chat session ending on one unexpected error, a weak date constraint, and an incorrect "Python 3.10+" claim. Review by the same AI that wrote the code is not independent; a human reviewer should still check it.
- **Documentation:** this README, the files in `docs/`, code comments and docstrings were written by the AI.
- **What the AI could not do:** it had no Gemini API key, so it never ran the real Gemini API. All LLM behavior in the tests is mocked, and the "expected answers" in §13 are hand-written illustrations.
- **Tool choices** (Gemini as the LLM, SQLite, the two-table schema, the five tools) follow the repository owner's requirements and instructions.

All claims in this repository are limited to what the tests and runs described in [Verification status](#verification-status) actually showed.
