"""Run the REAL agent loop + REAL MCP server WITHOUT a Gemini API key.

A small rule-based stand-in plays the role of Gemini: it decides which tool to call for each of the
example questions, then writes the final answer ONLY from the tool results it is handed back.
Use it to see the tool-calling lifecycle and logs; use `python agent.py` for the real Gemini model.

NOTE: tool *selection* here is scripted by keyword rules. In the real agent Gemini makes that decision.

Usage:  python scripts/offline_demo.py
"""

import asyncio
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent import InventoryAgent, Message, ToolCall, format_trace  # noqa: E402
from mcp_client import MCPClient, forward_env  # noqa: E402


class StandInLLM:
    model_name = "offline-stand-in (NOT Gemini)"

    async def generate(self, system_prompt, messages, tools):
        if messages[-1].role == "user":
            return self._choose_tools(messages[-1].text.lower())
        return self._write_answer(messages)

    # step 1: pick tools (this is the part Gemini does in real use)
    def _choose_tools(self, q: str) -> Message:
        today = date.today().isoformat()
        if "low stock" in q:
            call = ToolCall("get_low_stock_products", {})
        elif "sales" in q and "today" in q:
            call = ToolCall("get_sales_summary", {"start_date": today, "end_date": today})
        elif "highest revenue" in q:
            call = ToolCall("get_sales_summary", {})
        elif match := re.search(r"product id (\d+)", q):
            call = ToolCall("get_product_details", {"product_id": int(match.group(1))})
        elif "laptop" in q:
            call = ToolCall("search_products", {"query": "laptops"})
        else:
            return Message(role="model", text="I can only help with products, stock and sales.")
        return Message(role="model", tool_calls=[call])

    # step 2: answer strictly from the tool results that were sent back
    def _write_answer(self, messages) -> Message:
        outcome = next(m for m in reversed(messages) if m.role == "tool").outcomes[0]
        if outcome.is_error:
            return Message(role="model", text=f"I could not get that data: {outcome.content['error']}")
        data, name = outcome.content["result"], outcome.call.name
        if name == "get_low_stock_products":
            rows = "; ".join(f"{p['product_name']} ({p['stock_quantity']} left, threshold {p['low_stock_threshold']})" for p in data["products"])
            text = f"{data['count']} products are at or below their low-stock threshold: {rows}."
        elif name == "get_sales_summary" and data["start_date"] and data["total_transactions"] == 0:
            text = f"No sales are recorded for {data['start_date']}."
        elif name == "get_sales_summary" and data["start_date"]:
            text = f"Sales on {data['start_date']}: ${data['total_revenue']:,.2f} revenue, {data['total_units_sold']} units in {data['total_transactions']} sales."
        elif name == "get_sales_summary":
            top = data["sales_by_product"][0]
            text = f"{top['product_name']} generated the highest revenue: ${top['revenue']:,.2f} from {top['units_sold']} units."
        elif name == "get_product_details":
            text = (f"{data['product_name']} (ID {data['product_id']}, {data['category']}): ${data['price']:,.2f}, {data['stock_quantity']} in stock "
                    f"(threshold {data['low_stock_threshold']}, {data['stock_status']}). Sold {data['total_units_sold']} units for ${data['total_revenue']:,.2f}.")
        elif name == "search_products":
            total = sum(p["stock_quantity"] for p in data["products"])
            parts = " + ".join(f"{p['product_name']}: {p['stock_quantity']}" for p in data["products"])
            text = f"{total} laptops are in stock in total ({parts})."
        else:
            text = str(data)
        return Message(role="model", text=text)


QUESTIONS = [
    "How many laptops are available?",
    "Which products have low stock?",
    "What were our total sales today?",
    "Show me the details of product ID 2.",
    "Which product generated the highest revenue?",
    "Show me the details of product ID 9999.",
]


async def main() -> None:
    async with MCPClient(env=forward_env("DB_PATH")) as mcp:
        agent = InventoryAgent(mcp, StandInLLM(), on_event=print)
        print(f"MCP server '{mcp.server_name}' connected, tools discovered: {[t.name for t in mcp.tools]}\n")
        for question in QUESTIONS:
            print("=" * 100)
            print(f"You> {question}")
            answer = await agent.ask(question)
            print(f"\nAssistant> {answer.text}\n{format_trace(answer.tool_traces)}")
            print(f"  ({answer.rounds} LLM round(s), {answer.seconds:.2f}s)\n")


if __name__ == "__main__":
    asyncio.run(main())
