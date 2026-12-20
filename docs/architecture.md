# Architecture

This document describes how the system is built and how a question flows through it. It describes only what exists in the repository. For the *reasons* behind the choices, see [technical-decisions.md](technical-decisions.md).

- [1. Goals and constraints](#1-goals-and-constraints)
- [2. Components and processes](#2-components-and-processes)
- [3. Module map](#3-module-map)
- [4. Runtime flows](#4-runtime-flows)
- [5. The MCP contract: tools and schemas](#5-the-mcp-contract-tools-and-schemas)
- [6. Data layer](#6-data-layer)
- [7. Error handling architecture](#7-error-handling-architecture)
- [8. Configuration](#8-configuration)
- [9. Test architecture](#9-test-architecture)
- [10. Limits and constants](#10-limits-and-constants)
- [11. How to add a new tool](#11-how-to-add-a-new-tool)

## 1. Goals and constraints

| Goal | How the design serves it |
|---|---|
| Use a **real** MCP server and client, not Python functions pretending to be MCP | Server uses the official SDK's FastMCP; client uses `ClientSession` + `stdio_client`; they talk JSON-RPC over a real subprocess pipe. Tests start the real server. |
| The LLM must get facts only from tools | The agent has no database access; it only forwards tool results. Verified by an import-scanning test. |
| Beginner-readable, few dependencies | Three entry-point files, a flat layered package, standard-library SQLite, no frameworks. |
| Safe by default | Read-only tools, read-only SQLite connection, parameterized SQL, validated inputs, generic error messages. |
| Testable without paying for or depending on an LLM | The LLM sits behind a small interface (`LLMBackend`); tests use scripted and mocked backends. |

Non-goals: multi-user serving, authentication, writing data, production-scale performance.

## 2. Components and processes

Two operating-system processes run at once, plus the remote Gemini API:

```mermaid
flowchart LR
    U([User]) -->|question| A
    subgraph P1["Process 1: python agent.py"]
        A[InventoryAgent<br/>agent.py] --> G[GeminiBackend<br/>agent.py]
        A --> C[MCPClient<br/>mcp_client.py]
    end
    G <-->|HTTPS<br/>function calling| API[(Gemini API)]
    C <-->|JSON-RPC 2.0<br/>over stdio pipes| S
    subgraph P2["Process 2: python mcp_server.py (started by the client)"]
        S[FastMCP server<br/>5 tools] --> SV[services] --> DB[database layer]
    end
    DB --> F[(data/inventory.db<br/>SQLite file)]
```

- **Process 1** is the user-facing program. `MCPClient` starts Process 2 itself, using the same Python interpreter.
- **Process 2** is the MCP server. It is the only code that opens the database file at run time.
- The **Gemini API** is the only network dependency. The MCP server needs no network access.

## 3. Module map

| Path | Layer | Responsibility |
|---|---|---|
| `mcp_server.py` | MCP tools | Creates `FastMCP("inventory-assistant")`; registers 5 tools with `@mcp.tool(annotations=READ_ONLY)`; declares parameter types and constraints; `_run()` converts any failure into a safe `ToolError`; `main()` runs the stdio transport. |
| `inventory_mcp/server/schemas.py` | Contract | Pydantic output models (`SearchProductsResult`, `ProductDetails`, `StockCheckResult`, `LowStockResult`, `SalesSummary`, …). FastMCP turns them into each tool's output schema. |
| `inventory_mcp/server/services/*.py` | Business logic | `product_service` (search, details), `stock_service` (stock check, low stock, status rules), `report_service` (sales summary). No MCP imports. |
| `inventory_mcp/database/queries.py` | Data access | Parameterized SQL functions returning dicts; validates their inputs. |
| `inventory_mcp/database/connection.py` | Data access | `get_connection()` context manager (commit/rollback/close, read-only mode, foreign keys on), `fetch_all`, `fetch_one`, `execute`; wraps `sqlite3.Error` in `DatabaseError`. |
| `inventory_mcp/database/schema.sql`, `seed.py` | Data | DDL with constraints; idempotent sample-data loader (`initialize_database`). |
| `inventory_mcp/validation.py`, `errors.py`, `config.py` | Shared | Input checks, project exceptions, `DB_PATH` resolution. |
| `mcp_client.py` | MCP client | `MCPClient`: start server, handshake, discover tools, validate arguments against the discovered schema, call tools, translate failures, clean up; formatting helpers; `list`/`call` CLI. Imports nothing from the server side. |
| `agent.py` | Application | `InventoryAgent` (the loop), `GeminiBackend` (SDK adapter), schema conversion, system prompt, chat CLI. Imports `mcp_client`, the Gemini SDK and `mcp.types` (no server code, no `sqlite3`). |
| `scripts/` | Tooling | `seed_db.py`, `inspect_db.py`, `demo_client.py`, `offline_demo.py`. |

**Dependency rule:** `mcp_server.py → services → database → sqlite3` and `agent.py → mcp_client.py → MCP SDK`. The two stacks share no code except that both ends speak MCP. Tests enforce part of this rule (`test_assistant_code_cannot_touch_the_database_directly`).

## 4. Runtime flows

### 4.1 Start-up and discovery

```mermaid
sequenceDiagram
    participant Agent as agent.py
    participant Client as MCPClient
    participant Server as mcp_server.py
    Agent->>Client: async with MCPClient()
    Client->>Server: spawn subprocess (python mcp_server.py), connect stdio pipes
    Client->>Server: initialize
    Server-->>Client: serverInfo, capabilities (tools)
    Client->>Server: tools/list (follows pagination cursors)
    Server-->>Client: 5 tools: name, description, inputSchema, outputSchema, annotations
    Client-->>Agent: connected, client.tools populated
```

Tool **discovery** is the `tools/list` step. Nothing in `mcp_client.py` or `agent.py` names an inventory tool; whatever the server advertises is what the client can call and what the agent offers to the LLM. FastMCP builds each tool's `inputSchema` from the Python signature (types, `Field(ge=…, le=…, pattern=…)`, descriptions) and `outputSchema` from the return type annotation.

### 4.2 Lifecycle of one question

```mermaid
sequenceDiagram
    actor User
    participant Agent as InventoryAgent
    participant LLM as Gemini (via GeminiBackend)
    participant Client as MCPClient
    participant Server as MCP server
    participant DB as SQLite (read-only)
    User->>Agent: "Which products have low stock?"
    Agent->>Agent: validate question, ensure MCP is connected and tools exist
    loop up to 6 rounds
        Agent->>LLM: system prompt + conversation + tool declarations
        alt model asks for tools
            LLM-->>Agent: function_call(s): name, args, id
            Agent->>Client: call_tool(name, normalized args)
            Client->>Client: check name and args against discovered schema
            Client->>Server: tools/call
            Server->>DB: parameterized SELECT
            DB-->>Server: rows
            Server-->>Client: structuredContent or isError
            Client-->>Agent: ToolResult
            Agent->>LLM: function_response per call (result or error, same call id)
        else model answers in text
            LLM-->>Agent: final text
            Agent-->>User: answer + "[tools used: …]"
        end
    end
```

Step by step, as implemented:

1. `InventoryAgent.ask()` rejects empty or over-long (> 2000 characters) questions, then `_ensure_connected()`: if the MCP connection is down or no tools are known, it reconnects, and if that fails raises `AgentConnectionError` **before any LLM call**.
2. `GeminiBackend.generate()` converts the neutral conversation into Gemini `Content` objects, converts the discovered MCP tools into `FunctionDeclaration`s (`to_gemini_schema`), sets the system instruction, and **disables the SDK's automatic function calling**, so the application executes every tool itself.
3. If Gemini's reply contains function calls, the agent runs each one through `MCPClient.call_tool` (up to 5 per round; extra calls get an explicit error response so every call is answered).
4. Before sending, `normalize_arguments` fixes harmless LLM quirks (`2.0` → `2` for integer parameters, drops `null` for non-nullable parameters). `MCPClient` then checks required/unknown/mistyped arguments against the discovered schema; bad calls become error results for the model.
5. The server validates again (Pydantic), runs the service and SQL, and returns structured content. The agent wraps it as `{"result": data}` or, for tool errors, `{"error": message}` and sends it back as a `function_response` carrying the call's `id`.
6. The loop ends when Gemini answers with text. The agent stores the exchange for follow-up questions (last 6 questions kept) and returns the answer with a trace of the tools used. After 6 rounds without a final answer, it stops and says so.

Gemini's own reply object is stored unchanged in the history and replayed on the next request, so that provider-specific fields (such as "thought signatures" on newer models) are preserved.

### 4.3 Shutdown

Leaving `async with MCPClient()` closes the session and the stdio pipes, and the SDK terminates the server process. Tests verify, using the server's process ID, that the process is gone after a normal exit, after an exception in the caller's code, after a crash, and after a hung start-up.

## 5. The MCP contract: tools and schemas

| Tool | Parameters (type, constraints) | Result model |
|---|---|---|
| `search_products` | `query: str` (1–100), `category: str \| None` (≤ 100), `limit: int` (1–50, default 10) | `SearchProductsResult` (`count`, `total_matches`, `truncated`) → `products: list[ProductSummary]` |
| `get_product_details` | `product_id: int` (≥ 1) | `ProductDetails` (incl. `stock_status`, all-time units/revenue, `last_sale_date`) |
| `check_stock` | `product_id: int \| None` (≥ 1), `product_name: str \| None` (1–100); exactly one | `StockCheckResult` |
| `get_low_stock_products` | none | `LowStockResult` (`count`, `total_low_stock`, `truncated`) → `products: list[LowStockProduct]` |
| `get_sales_summary` | `start_date`, `end_date`: `str \| None`, pattern `YYYY-MM-DD`, inclusive | `SalesSummary` → `sales_by_product: list[ProductSales]` |

All tools carry `readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False`.

**Partial results are explicit.** A list tool that can return fewer rows than exist also reports the true total and a `truncated` flag, and the system prompt forbids totalling or ranking from a partial list. (Without this, a model summing 10 of 28 matches would give a confident, wrong total.)

`stock_status` is computed in one place (`stock_service.stock_status`): `out_of_stock` if quantity ≤ 0, `low_stock` if quantity ≤ threshold, else `in_stock`.

Integer parameters reject booleans through a `BeforeValidator` placed after the `Field(...)` constraint; this matters because Pydantic would otherwise silently convert `true` to `1`.

## 6. Data layer

- **Two tables**, `products` and `sales` (DDL in the README and `schema.sql`), joined by `sales.product_id`.
- **Connections** are opened per call: `get_connection(db_path, read_only=True)` uses SQLite's `mode=ro` URI, so even a bug cannot modify data. Write mode exists only for the seed script and for tests.
- **Parameterized SQL only.** User text is bound with `?`; `LIKE` patterns escape `%`, `_` and `\`.
- **Optional date filters** use one statement for both cases: `(? IS NULL OR s.sale_date >= ?) AND (? IS NULL OR s.sale_date <= ?)`. Dates are validated as real calendar dates before reaching SQL.
- **Revenue** is always summed from `sales.total_amount` (the price at the time of sale), never recomputed from the current catalog price.
- **Seeding** assigns fixed IDs and uses `INSERT OR IGNORE`, so it is repeatable and never overwrites edited data. Sale dates are generated relative to the day of first seeding with a fixed random seed.

## 7. Error handling architecture

Failures are classified by *who can act on them*:

| Kind | Raised/handled where | What the caller sees |
|---|---|---|
| **Bad input** (wrong type, range, date) | Pydantic in the tool signature; `validation.py` in services/queries | MCP result with `isError: true` and a readable message. |
| **Domain errors** (`ProductNotFoundError`, `AmbiguousProductError`) | services | `isError` result naming the product / listing candidates. |
| **Infrastructure errors on the server** (`DatabaseError`, anything unexpected) | `mcp_server._run()` | `isError` result with a **generic** message; details logged to stderr only. |
| **Bad call from the client side** (unknown tool, missing/unknown/mistyped argument) | `MCPClient.call_tool` | `UnknownToolError` / `InvalidToolArgumentsError`; the agent converts them into `{"error": …}` for the model. |
| **Connection problems** (cannot start, timeout, server died) | `MCPClient` | `ServerConnectionError`; the agent reconnects once and retries, else `AgentConnectionError`. |
| **LLM problems** | `GeminiBackend._translate_api_error` | `LLMError` (retry 429/5xx/network, 3 attempts, 2 s then 4 s); auth/model errors fail immediately with advice. |

Design rule: **a tool failure is data for the model, not a reason to guess.** The `isError` message is passed to the LLM unchanged (as `{"error": …}`, with no `result` key), and the system prompt tells the model to report errors and missing data plainly. A connection failure is different: it raises, because without tools the model must not be asked at all.

## 8. Configuration

All configuration is by environment variable (optionally loaded from `.env`); nothing is stored in code.

| Variable | Read by | Meaning |
|---|---|---|
| `DB_PATH` | `inventory_mcp/config.py` | SQLite file; default `data/inventory.db`. |
| `LOG_LEVEL` | `mcp_server.py` | Server log level (stderr). |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | `agent.py` | API key (never printed). |
| `GEMINI_MODEL` | `agent.py` | Model id; default alias `gemini-flash-latest` (unverified against the live API). |
| `GEMINI_TEMPERATURE` | `agent.py` | Optional float. |

The MCP SDK starts servers with a trimmed environment, so `agent.py` and `mcp_client.py` forward only `DB_PATH` and `LOG_LEVEL` (`forward_env`). The server's own `.env` loader (`inventory_mcp/config.py`) reads only those two keys, so `GEMINI_API_KEY` never enters the server process. An invalid `LOG_LEVEL` is ignored with a warning.

## 9. Test architecture

- **Layers tested separately:** database (`test_database.py`), services against hand-calculated data (`test_known_data.py`, `test_services.py`), the live MCP server over raw JSON-RPC (`test_server_startup.py`) and through a client session (`test_mcp_tools.py`), the client (`test_mcp_client.py`), validation matrix (`test_input_validation.py`), the Gemini adapter (`test_gemini_backend.py`), the agent with scripted LLMs (`test_agent.py`, `test_agent_cli.py`) and with a mocked Gemini SDK client end to end (`test_agent_gemini_integration.py`).
- **Real vs mocked:** the MCP server, client, database and agent loop are real in the integration tests; only the Gemini HTTP API is replaced. `tests/fake_servers/` holds tiny stand-in MCP servers (echo, crash on call, exit immediately, hang) for failure tests.
- **Isolation:** `tests/conftest.py` points `DB_PATH` at a throw-away database, forces any default `MCPClient` to use it (with `LOG_LEVEL` pinned), removes real Gemini keys from the environment, and fails the session if `data/inventory.db` changes. The suite therefore gives the same result whatever the developer's own `.env` contains.
- **Markers:** tests that start a server subprocess are marked `integration` (`-m "not integration"` skips them).
- **Timeouts:** `pytest-timeout` (90 s per test) stops a hung subprocess from freezing the run.
- **Coverage** includes the server subprocess by forwarding coverage's environment variables to it.

## 10. Limits and constants

| Constant | Value | Where |
|---|---|---|
| Question length | 2000 characters | `agent.py` |
| LLM ↔ tool rounds per question | 6 | `agent.py` (`MAX_TOOL_ROUNDS`) |
| Tool calls honoured per round | 5 | `agent.py` (`MAX_CALLS_PER_ROUND`) |
| Remembered previous questions | 6 | `agent.py` (`MAX_HISTORY_TURNS`) |
| Gemini attempts / backoff | 3 attempts, 2 s then 4 s | `GeminiBackend` |
| Gemini HTTP timeout | 60 s | `GeminiBackend` |
| MCP connect timeout / call timeout | 15 s / 30 s | `MCPClient` |
| Search limit | 1–50 results | `mcp_server.py` |
| Low-stock list cap | 100 products (`truncated` flags more) | `stock_service` (`LOW_STOCK_LIST_CAP`) |

## 11. How to add a new tool

1. **Query:** add a parameterized function to `inventory_mcp/database/queries.py` (validate inputs).
2. **Result model:** add a Pydantic model to `inventory_mcp/server/schemas.py`.
3. **Service:** add a function to the matching `services/*_service.py` that opens `get_connection(..., read_only=True)` and returns the model.
4. **Tool:** in `mcp_server.py`, add a function with `@mcp.tool(annotations=READ_ONLY)`, typed `Annotated[..., Field(...)]` parameters, a docstring (this becomes the description the LLM reads), and `return _run(service_function, ...)`.
5. **Nothing else.** The client and agent discover the new tool automatically.
6. **Tests:** add expected-value tests to `test_known_data.py`, invalid-input cases to `test_input_validation.py`, and update the expected tool list in `test_server_startup.py`, `test_mcp_tools.py`, `test_mcp_client.py`.
