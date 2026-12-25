# Technical decisions

Each entry gives the **context**, the **decision**, the **alternatives** considered and the **consequences**, including downsides. Where a decision was changed during development because of something the tests revealed, that is stated.

| # | Decision |
|---|---|
| [1](#1-use-the-model-context-protocol-mcp) | Use MCP between the assistant and the data tools |
| [2](#2-use-fastmcp-from-the-official-sdk) | FastMCP from the official SDK |
| [3](#3-use-the-stdio-transport) | stdio transport |
| [4](#4-use-sqlite) | SQLite |
| [5](#5-two-table-schema-with-simple-types) | Two-table schema with simple types |
| [6](#6-layered-server-tools--services--database) | Layered server: tools → services → database |
| [7](#7-small-set-of-dedicated-read-only-tools) | Dedicated read-only tools instead of free-form SQL |
| [8](#8-how-tool-discovery-works) | How tool discovery works |
| [9](#9-how-the-llm-calls-mcp-tools) | How the LLM calls MCP tools |
| [10](#10-gemini-as-the-llm-configured-by-environment) | Gemini as the LLM, configured by environment |
| [11](#11-error-model) | Error model |
| [12](#12-validate-at-three-layers) | Validation at three layers |
| [13](#13-keeping-the-model-honest) | Keeping the model honest, and the limits of that |
| [14](#14-testing-strategy) | Testing strategy |
| [15](#15-decisions-revised-during-development) | Decisions revised during development |
| [16](#16-known-trade-offs) | Known trade-offs |

---

## 1. Use the Model Context Protocol (MCP)

**Context.** The assignment required a real MCP implementation. Independently of that, the problem (an LLM that must answer from live business data) needs a clean boundary between the model and the data.

**Decision.** Expose all data access as MCP tools served by a separate MCP server process, and have the AI application reach them only through an MCP client.

**Why MCP rather than calling Python functions from the agent:**

- **A real boundary.** The agent process contains no database code. A test enforces this by scanning imports. The model can reach data only through the tools' typed, validated interface.
- **Self-describing tools.** The server publishes each tool's name, description and JSON schema. The agent does not need to be edited when a tool is added or changed (decision 8).
- **Standard protocol.** The same server could be used by another MCP-capable client without change. (This was not tested here; only this project's own client was used.)
- **Process isolation.** A crash or hang in the server cannot take down the assistant; the client detects it and recovers or reports it (tested with servers that crash and hang).

**Alternatives.** (a) Plain Python functions registered with the LLM SDK: simpler, but it would not be MCP and would put database code in the agent process. (b) A REST API: a reasonable choice, but it would need its own tool-description format and a web framework, and it was not the requirement.

**Consequences.** More moving parts (two processes, a protocol, async code) than direct function calls. This cost is real for a project this small; it is accepted because MCP was the point of the exercise.

## 2. Use FastMCP from the official SDK

**Decision.** Use `mcp.server.fastmcp.FastMCP`, which ships inside the official `mcp` package, for the server, and the same package's `ClientSession`/`stdio_client` for the client.

**Alternatives.** The separately distributed `fastmcp` package has its own API and release cycle. Using the official package means a single dependency that provides both server and client and matches the requirement to use "the MCP Python SDK".

**Consequences.** The version is pinned below v2 (`mcp>=1.10,<2`) so that a future major release does not silently break the imports. Behavior was checked against the installed version (1.30.0) before writing code, for example that structured output is generated from return annotations and that exceptions become `isError` results.

## 3. Use the stdio transport

**Decision.** The client starts the server as a child process and exchanges JSON-RPC messages over its stdin/stdout.

**Why.** No ports, no authentication, no network configuration; it is the standard transport for local MCP servers; the server's lifetime is tied to the client's, so cleanup is automatic.

**Consequences.**
- stdout is the protocol channel, so server code must never `print()`. A test sends raw JSON-RPC and asserts every stdout line is valid JSON-RPC; logs go to stderr.
- One client per server process; not suitable for sharing the server between users. Moving to HTTP transport is listed as future work and was not attempted.
- The SDK launches the server with a trimmed environment, so settings such as `DB_PATH` are forwarded explicitly.

## 4. Use SQLite

**Context.** The data set is small (30 products, 150 sales), read-only from the server's point of view, and must be easy for a reviewer to set up.

**Decision.** SQLite through the standard-library `sqlite3` module.

**Why.** Zero installation and no server to run; a single file that is easy to create, reset and inspect; transactions and constraints (`CHECK`, `UNIQUE`, foreign keys) that let the database itself reject bad data; read-only open mode (`mode=ro`) gives a hard guarantee that query tools cannot modify data.

**Alternatives.** PostgreSQL/MySQL would add a server, credentials and deployment steps with no benefit at this scale. An ORM (SQLAlchemy) was avoided to keep the SQL visible and the dependency list short.

**Consequences.** Limited concurrency for writers (irrelevant while the server is read-only) and a single-machine deployment. Nothing was measured beyond the sample data; performance at larger scale is untested. Queries are plain SQL in one module (`queries.py`), so moving to another database would mean rewriting that module and the connection helper.

## 5. Two-table schema with simple types

**Decision.** `products` (with `category` as a text column) and `sales` (one product per row), as specified for the assessment. This replaced an earlier design with separate `categories` and `sale_items` tables.

**Notable choices.**
- `low_stock_threshold` is per product, because a sensible threshold for a phone cable differs from one for a laptop.
- `sales.unit_price` and `total_amount` are stored with the sale so historical revenue does not change when the catalog price changes (tested: a product sold at $9.99 and now priced $10.00 still contributes $99.90 for 10 units).
- A `CHECK` ties `total_amount` to `quantity_sold * unit_price`, and `sale_date` must match `YYYY-MM-DD`, so inconsistent rows cannot be inserted.
- Seeding is idempotent through fixed primary keys and `INSERT OR IGNORE`.

**Trade-offs (accepted, listed as future work).** Money is stored as `REAL` for simplicity; production systems should use integer cents or decimals. Free-text categories can drift ("Laptop" vs "Laptops"). A sale holds one product; real orders have several lines.

## 6. Layered server: tools → services → database

**Decision.** `mcp_server.py` holds only tool declarations and error translation; `services/` holds business rules (for example the stock-status rule and name resolution); `database/` holds SQL.

**Why.** Services and queries are plain Python, so most logic is unit-tested in-process in milliseconds (`test_known_data.py`, `test_services.py`) without starting a server, while a smaller set of tests exercises the real MCP path. It also keeps the MCP-specific code small enough to read in one sitting.

**Cost.** Several small files for a small project, and some validation appears twice (decision 12).

## 7. Small set of dedicated, read-only tools

**Decision.** Five narrow tools (search, details, stock check, low stock, sales summary); no tool writes; no raw-SQL tool.

**Why.**
- *Safety:* a general `run_sql` tool would let a model (or injected text) read anything or, if write-capable, change anything. Narrow tools can be validated precisely.
- *Reliability:* models call small, well-described tools more reliably than they write correct SQL for an unfamiliar schema (a general expectation; not measured here).
- *Verifiability:* each tool has exact, testable output.

**Design details.** `check_stock` takes `product_id` **or** `product_name` (two optional parameters rather than one string-or-number parameter, which is simpler for models and for schemas). A name is resolved exact-match first, then unique partial match; several partial matches raise an error that lists the candidates with their IDs so the model can retry. `search_products` matches name or category only, not descriptions (see decision 15).

**Consequences.** The assistant can only answer what the tools anticipate. Profit, supplier or customer questions are out of scope, and the system prompt tells the model to say so.

## 8. How tool discovery works

1. After the MCP handshake, `MCPClient.connect()` calls `session.list_tools()` (following `nextCursor` pagination) and stores the result in a dictionary keyed by tool name.
2. Each entry is a `Tool` object with `name`, `description`, `inputSchema` (JSON Schema), `outputSchema` and `annotations`.
3. On the server side these are generated by FastMCP, not written by hand: parameter types and `Field(ge=, le=, min_length=, pattern=, description=)` become the input schema; the return type (a Pydantic model) becomes the output schema; the function's docstring becomes the description.
4. The client uses the discovered schema to **reject bad calls before sending them** (unknown tool with a "did you mean" hint; missing, unknown or mistyped arguments).
5. The agent uses the same list to build the LLM's function declarations (decision 9) and to print `/tools`.

**Proof that nothing is hard-coded:** `test_tools_are_discovered_not_hardcoded` starts the same `MCPClient` against an unrelated test server whose tools are `echo`, `shout` and `die`; the client discovers exactly those and can call them. (`scripts/demo_client.py` does contain example arguments for the inventory tools, but that is demo data, not client logic.)

**Limitation.** Tools are discovered once per connection (and again after a reconnect). Handling the MCP `tools/list_changed` notification at run time is not implemented.

## 9. How the LLM calls MCP tools

The LLM does not speak MCP. The application translates between two protocols:

```
Gemini  ⇄  function calling (SDK objects)  ⇄  agent.py  ⇄  MCP (JSON-RPC)  ⇄  server
```

**Declaring the tools.** `build_function_declarations()` turns each discovered MCP tool into a Gemini `FunctionDeclaration`. `to_gemini_schema()` adapts the JSON Schema to the subset Gemini accepts: `anyOf: [X, null]` becomes `nullable: true`, defaults are written into the description, titles are dropped, `$ref`s are resolved, and tools with no parameters omit `parameters` entirely. Tests check that all five real tools convert to valid declarations.

**Manual loop, automatic function calling disabled.** The Gemini SDK can execute Python functions automatically. This project turns that off (`AutomaticFunctionCallingConfig(disable=True)`) so that the application runs every tool through the MCP client. That keeps the "LLM → MCP tool" path explicit, observable (`-v` logs each step), limited (6 rounds, 5 calls per round) and testable.

**The cycle** (`InventoryAgent.ask`):

1. Send the user's question, conversation history, system prompt and tool declarations.
2. If the reply contains `function_call` parts, execute each through `MCPClient.call_tool`, after normalizing LLM quirks (`2.0` → `2` for integers; `null` dropped for non-nullable parameters).
3. Send back one `function_response` per call, carrying the same call `id`, whose content is `{"result": <tool output>}` on success or `{"error": "<message>"}` when the tool or the call failed.
4. Repeat until the model replies with text, then show it together with the list of tools used.

**Why errors go back to the model.** If the model asks for an unknown product, the correct answer is "that product doesn't exist", which the model can only give if it is told. Passing the error (rather than raising, or substituting a default) also avoids any code path that could produce a made-up number. A test asserts that the response after a failure is exactly `{"error": "No product found with product_id 9999."}` with no `result` key.

**Provider details handled.** The model's own reply object is stored in the history and replayed unchanged, which preserves provider-specific fields such as thought signatures used by newer models. This was implemented from the SDK's documented types and verified only against mocks (see decision 16).

**Provider independence.** The loop uses neutral `Message`/`ToolCall`/`ToolOutcome` objects and a two-method `LLMBackend` protocol; only `GeminiBackend` knows Gemini types. Tests use scripted backends that implement the same protocol.

## 10. Gemini as the LLM, configured by environment

**Decision.** Use Gemini through the `google-genai` SDK, the package Google's current documentation uses at the time of writing. The model id and API key are read from environment variables (`GEMINI_MODEL`, `GEMINI_API_KEY`).

**Why Gemini.** The repository owner had a Gemini API key and asked for a Gemini model. The agent loop itself is provider-neutral.

**Why the model is not hard-coded.** Model names change and are retired; sources consulted while writing the code disagreed about which were current. The default is the alias `gemini-flash-latest`, and `python agent.py --list-models` lists the models a given key can use.

**Honest limitation.** No API key was available during development, so the default alias, `--list-models`, the live request/response format and real answer quality were **never exercised against the real service**. They were implemented from the SDK's types and documentation and tested with mocks. This is the single largest unverified area of the project.

## 11. Error model

Three kinds of failure are deliberately handled differently (details in [architecture.md §7](architecture.md#7-error-handling-architecture)):

1. **The tool ran and reported a problem** → returned to the model as data.
2. **The call itself was malformed** (unknown tool, wrong arguments) → refused by the client without contacting the server; converted to an error for the model.
3. **The infrastructure failed** (server cannot start, died, timed out; LLM unreachable) → exceptions, retries where sensible, and clear user messages. If tools are unavailable the model is **not called**, because an LLM without tools is the situation in which it is most likely to invent answers.

**Security-motivated detail.** Unexpected exceptions on the server are logged to stderr but reach the client only as a generic message, because the SDK would otherwise forward the raw exception text (which can contain file paths or SQL). Tests assert that paths, "sqlite" and tracebacks never appear in client-visible errors.

## 12. Validate at three layers

- **Tool signature (Pydantic):** types and ranges, published in the schema so well-behaved clients can respect them.
- **Service/query layer (`validation.py`):** the same rules again, plus checks Pydantic cannot express (real calendar dates, start ≤ end, exactly one of `product_id`/`product_name`). This protects the services when they are used without MCP.
- **Client:** quick structural checks against the discovered schema, to avoid a round trip for obviously wrong calls.

The duplication is intentional defence in depth, at the cost of keeping rules consistent. One inconsistency was found by testing (decision 15, boolean values).

## 13. Keeping the model honest

Measures in place:

- **System prompt rules:** facts only from tool results of the current conversation; call tools first; quote numbers exactly and show any addition; report empty results and errors plainly; say "not available" for questions the tools cannot answer; resolve "today" using an injected current date.
- **Structural measures:** the model has no other data source; tool errors are passed through unmodified; the model is never called without tools; a runaway loop is cut off.
- **Visibility:** each answer lists the tools used, and says explicitly when none were used.

**Limits.** These measures reduce, but cannot eliminate, wrong answers. A model can still misread a result, mis-add numbers, or answer without tools (which is then visible but not prevented). Prompt injection through stored text (such as product descriptions) is not mitigated. Whether real Gemini follows the prompt well is unverified (decision 10).

## 14. Testing strategy

- **Hand-calculated test data.** `test_known_data.py` uses a six-product, six-sale database whose expected results (revenue totals, date-range results, threshold boundaries) were worked out on paper and are written as literals. Tests that merely compare code output with other code output would pass even if both were wrong.
- **Real server, real protocol.** Integration tests spawn the real server; one file talks raw JSON-RPC with no client library at all.
- **Mock only the network.** The LLM boundary is mocked at two levels: scripted backends for the agent loop, and a fake Gemini SDK client so that the real `GeminiBackend` (schema conversion, message conversion, retries, error translation) is also exercised.
- **Isolation by construction.** A session fixture redirects the database, forces default clients onto it and fails the run if the real database file changes.
- **Failure tests are first-class:** crashing, hanging and instantly exiting servers; deleted database; 401/403/404/429/503 from the LLM; blocked and empty replies.
- **One-off mutation check.** After writing the tests, eight bugs were injected by hand (for example `<` instead of `<=` in the low-stock rule, ignoring `end_date`, revenue from the catalog price, booleans accepted, error text leaking database details, the agent dropping tool results or reporting errors as success) and each was caught by at least one test. The script used was temporary and is not part of the repository, so this is not reproducible from the repo.

## 15. Decisions revised during development

| Change | What prompted it |
|---|---|
| `search_products` limited to name/category (it initially also searched descriptions) | A test showed "laptops" returning a charger described as "for laptops"; name/category matches the requirement and is more predictable. |
| Server rejects `true`/`false` for integer parameters | Probing with a client showed `product_id: true` returned product 1, because Pydantic converts booleans before the service layer's check could run. Fixed with a `BeforeValidator`; the first attempt changed the published schema (`ge` instead of `minimum`), which tests caught and the annotation order corrected. |
| Server errors are never forwarded raw | The SDK's default forwards the exception text of unexpected errors. |
| Raw-protocol test harness waits for replies before closing stdin | An early version closed stdin immediately and dropped in-flight replies; this was a test flaw, not a server defect. |
| Coverage includes the server subprocess | Coverage initially under-reported the server (58 %) because the SDK strips the environment variables coverage needs; they are now forwarded in test setup only. |
| Two-table schema (was categories/products/sales/sale_items) | Simplified to match the assessment's specified tables. |
| Anthropic → Gemini as LLM provider | Repository owner's available API key. |
| Lists report `total_*` and `truncated` | Review found `search_products` returned 10 of 28 matches with nothing to say more existed, so a model could total a partial list and state it confidently. |
| Server `.env` loader reads only `DB_PATH`/`LOG_LEVEL` | Review found the server process loaded `GEMINI_API_KEY` from `.env` although it never needs it (least privilege). |
| Invalid `LOG_LEVEL` falls back to WARNING | Review found a typo crashed the server at start-up with a traceback. |
| Chat loop survives unexpected exceptions | Review found one programming error ended the whole interactive session. |
| `sale_date` constraint checks for real dates (`IS NOT NULL` is essential) | Review found `2026-13-45` was accepted; the first idea, `date(x) = x`, would still have passed because a CHECK that evaluates to NULL passes. |
| Dead query function `get_sales_for_product` removed | Used only by its own tests. |
| Dependency lower bounds raised to the tested versions; Python 3.11+ required | Review found the "3.10+" claim was wrong (`google-genai` needs 3.11+) and the old lower bounds had never been tested. |
| `call_timeout` applies to tool calls only, not to the start-up handshake or tool discovery | A full test run under load failed with "Could not connect ... Waited 1.0 seconds": the session-wide read timeout was also limiting `initialize()`. Start-up is now bounded only by `connect_timeout` (15 s); a regression test uses `call_timeout=0.2` and must still connect. Slow starts (for example on Windows) were the realistic trigger. |
| Test suite made hermetic (ignores the developer's `.env`) | Running the suite from a copy with a messy `.env` made tests fail or behave differently; a real key in `.env` could also have let a test reach the real API. |

## 16. Known trade-offs

- **Unverified against real Gemini** (decision 10): treat live behavior as unproven.
- **Data privacy:** question text and tool results are sent to Google's API.
- **Sample dates are relative to the seeding day**, so date-dependent questions ("today", "last 7 days") give different results on different days. All-time figures are stable.
- **Single-user, local, stdio only;** no authentication; read-only.
- **Short, in-memory conversation history** (last 6 questions, lost on exit); earlier answers can be stale if data changes, so the prompt asks the model to re-query when needed.
- **Linux only** was used for testing (Python 3.11, 3.12, 3.13). Python 3.10 is not supported because `google-genai` requires 3.11+.
- **Synchronous tools** block the single-threaded server during a slow query (a call that exceeds the client's timeout is reported, but the next call waits too). Making the tools `async` with a worker thread would fix it; it was judged unnecessary for a local single-client tool.
- **Arithmetic by the model** (for example summing stock across models) is not computed by a tool; a `total_stock` field or tool would remove this risk and is a sensible next step.
