"""MCP server exposing the supply-chain database as read-only tools and resources.

    python -m scagent.server                       # stdio transport (for agents, Claude Desktop, Gemini CLI, VS Code)
    python -m scagent.server --http --port 8765    # streamable HTTP transport

Any MCP client can use it; the SQL agent in this repo is one such client.
"""
from __future__ import annotations

import argparse
import os

from mcp.server.mcpserver import MCPServer

from .db import SupplyChainDB

INSTRUCTIONS = (
    "Read-only access to a company's supply-chain database (suppliers, products, inventory, purchase orders, "
    "shipments, customers, sales orders). Read the glossary first for business definitions. "
    "Explore with list_tables / describe_table / distinct_values, then answer with run_sql (SELECT only)."
)


def build_server(db: SupplyChainDB | None = None) -> MCPServer:
    db = db or SupplyChainDB(os.getenv("SCAGENT_DB"), audit_log=os.getenv("SCAGENT_AUDIT_LOG"))
    server = MCPServer("supplychain-db", instructions=INSTRUCTIONS, version="1.0.0")

    @server.tool(description="List all tables with their row counts and a one-line description.")
    def list_tables() -> dict:
        return db.list_tables()

    @server.tool(description="Columns, types, keys, foreign keys and the commented CREATE statement of one table. "
                             "Comments explain units and status codes.")
    def describe_table(table: str) -> dict:
        return db.describe_table(table)

    @server.tool(description="Return the first n rows (max 20) of a table, to see real values and formats.")
    def sample_rows(table: str, n: int = 5) -> dict:
        return db.sample_rows(table, n)

    @server.tool(description="Distinct values of a column with their counts (max 100). Use it before filtering "
                             "on text/status columns, to get exact spellings.")
    def distinct_values(table: str, column: str, limit: int = 25) -> dict:
        return db.distinct_values(table, column, limit)

    @server.tool(description="Run ONE read-only SQLite SELECT (or WITH ... SELECT) query. Returns columns and rows "
                             "(max_rows default 200, cap 1000), or an error with a hint. Writes are rejected.")
    def run_sql(sql: str, max_rows: int = 200) -> dict:
        return db.run_sql(sql, max_rows)

    @server.tool(description="Business glossary: definitions of revenue, spend, on-time delivery, lead time, "
                             "available stock and units.")
    def get_glossary() -> str:
        return db.glossary()

    @server.resource("schema://ddl", name="schema", description="Commented CREATE TABLE statements for all tables.",
                     mime_type="text/plain")
    def schema_resource() -> str:
        return db.schema_text()

    @server.resource("docs://glossary", name="glossary", description="Business definitions.", mime_type="text/plain")
    def glossary_resource() -> str:
        return db.glossary()

    return server


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", action="store_true", help="serve over streamable HTTP instead of stdio")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 inside Docker")
    a = ap.parse_args()
    server = build_server()
    if a.http:
        server.run("streamable-http", host=a.host, port=a.port)
    else:
        server.run("stdio")


if __name__ == "__main__":
    main()
