# Test suite guide

| Requirement | Where it is tested |
|---|---|
| 1. Server starts | `test_server_startup.py` (raw JSON-RPC handshake, clean stdout, clean shutdown, no DB) |
| 2. Tool discovery | `test_server_startup.py`, `test_mcp_tools.py`, `test_mcp_client.py` |
| 3. Search | `test_known_data.py`, `test_services.py`, `test_database.py`, `test_mcp_tools.py` |
| 4. Invalid product ids | `test_known_data.py`, `test_input_validation.py`, `test_mcp_tools.py` |
| 5. Stock quantities | `test_known_data.py`, `test_services.py` |
| 6. Low-stock thresholds | `test_known_data.py` (boundaries), `test_services.py` |
| 7. Sales revenue | `test_known_data.py` (hand-calculated), `test_services.py` |
| 8. Invalid inputs | `test_input_validation.py` (services, server, client), `test_database.py` |
| 9. MCP client calls tools | `test_mcp_client.py`, `test_mcp_tools.py` |
| 10. Assistant + tool failures | `test_agent_gemini_integration.py`, `test_agent.py`, `test_agent_cli.py`, `test_gemini_backend.py` |

Safety: `conftest.py` isolates the database (see its docstring). `fake_servers/` holds tiny stand-in MCP servers
used to test crashes, hangs and dynamic discovery.
