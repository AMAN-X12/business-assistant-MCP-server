"""Smoke tests for the demo and tooling scripts shipped in scripts/ (run as a user would, on a temp database)."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_script(name, db_path):
    env = {**os.environ, "DB_PATH": str(db_path)}
    return subprocess.run([sys.executable, f"scripts/{name}"], cwd=ROOT, env=env, capture_output=True, text=True,
                          timeout=120, check=False)


def test_demo_client_script_passes_all_its_own_checks(db_path):
    result = run_script("demo_client.py", db_path)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-1500:]
    assert "14/14 checks passed" in result.stdout and "[FAIL]" not in result.stdout


def test_offline_demo_runs_the_real_agent_loop_without_an_api_key(db_path):
    result = run_script("offline_demo.py", db_path)
    out = result.stdout
    assert result.returncode == 0, out[-1500:] + result.stderr[-1500:]
    assert out.count("[tools used:") == 6                                     # six questions, each answered via a tool
    assert "No product found with product_id 9999" in out                       # the failure case is shown, not hidden
    assert "Apple MacBook Air 13-inch generated the highest revenue" in out    # computed from real tool output
    assert "NOT Gemini" in out                                                 # the stand-in is labelled as such


def test_scripts_use_the_database_they_are_told_to_use(tmp_path):
    from inventory_mcp.database.connection import execute, get_connection
    from inventory_mcp.database.seed import initialize_database
    db = tmp_path / "custom.db"
    initialize_database(db)
    with get_connection(db) as conn:
        execute(conn, "UPDATE products SET stock_quantity = 777 WHERE product_id = 7")
    result = subprocess.run([sys.executable, "mcp_client.py", "call", "check_stock", "product_id=7"], cwd=ROOT,
                            env={**os.environ, "DB_PATH": str(db)}, capture_output=True, text=True, timeout=60, check=False)
    assert "stock_quantity: 777" in result.stdout
