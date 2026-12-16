"""Read-only access to the supply-chain database: the logic behind every MCP tool.

Defence in depth, so that a model (or a prompt-injected question) can never change data:
  1. The connection is opened read-only (`mode=ro`).
  2. A SQLite authorizer allows only SELECT / READ / FUNCTION / RECURSIVE actions; everything else
     (INSERT, PRAGMA, ATTACH, ...) is denied by the engine itself.
  3. sqlglot checks that the text is a single SELECT-style query before it reaches SQLite, so the
     model gets a clear error message instead of a cryptic one.
  4. A progress handler aborts queries that run longer than `timeout_s`; results are capped at `max_rows`.
Errors come back as data with a hint (closest table/column names), which the agent uses to fix itself.
"""
from __future__ import annotations

import difflib
import json
import re
import sqlite3
import time
from pathlib import Path

import sqlglot
from sqlglot import exp

from .data import DEFAULT_DB, generate

TABLE_DOCS = {
    "suppliers": "Vendors the company buys from, with contract lead time and buyer rating.",
    "warehouses": "The 5 distribution centres.",
    "products": "Item master: category, standard cost and list price (paise), primary supplier, active flag.",
    "inventory": "Current stock per warehouse and SKU (snapshot as of 2025-12-31).",
    "purchase_orders": "Orders placed with suppliers (header). Status codes OP/PR/RC/CX.",
    "po_lines": "Lines of each purchase order: SKU, quantity ordered/received, cost.",
    "shipments": "Inbound shipments for purchase orders, with carrier and delivery dates.",
    "customers": "Customers with city and segment.",
    "sales_orders": "Customer orders (header), fulfilled from a warehouse.",
    "sales_order_lines": "Lines of each sales order: SKU, quantity, price, discount.",
}

GLOSSARY = """Business glossary (definitions used by the planning team):
- Money: every *_paise column is an integer amount in paise. Divide by 100 for rupees (INR).
- Available stock = inventory.on_hand - inventory.reserved.
- Below reorder point: available stock < inventory.reorder_point.
- Net sales revenue = SUM(qty * unit_price_paise * (1 - discount_pct / 100.0)) over sales_order_lines,
  counting only sales orders with status 'SHIPPED' (exclude PENDING, CANCELLED and RETURNED).
- Purchase spend = SUM(qty_ordered * unit_cost_paise) over po_lines, excluding cancelled POs (status 'CX').
- On-time delivery: a DELIVERED shipment whose delivered_date <= the purchase order's promised_date.
  On-time rate = on-time deliveries / delivered shipments.
- Actual lead time (days) = julianday(shipments.delivered_date) - julianday(purchase_orders.order_date),
  for delivered shipments.
- Receipt fill rate of a PO = SUM(qty_received) / SUM(qty_ordered) over its lines.
- Dates are ISO text 'YYYY-MM-DD'; use strftime / julianday for date arithmetic. Data covers 2025.
"""

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
_BLOCKED_FUNCTIONS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}
_WRITE_NODES = tuple(getattr(exp, n) for n in ("Insert", "Update", "Delete", "Drop", "Create", "Alter", "Command",
                                                 "Merge", "TruncateTable", "Pragma", "Attach", "Detach")
                     if hasattr(exp, n))
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _authorizer(action, arg1, arg2, db_name, source):
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in _BLOCKED_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def check_sql(sql: str) -> str | None:
    """Return an error message if `sql` is not a single read-only query, else None."""
    text = (sql or "").strip().rstrip(";").strip()
    if not text:
        return "Empty SQL."
    try:
        statements = [s for s in sqlglot.parse(text, read="sqlite") if s is not None]
    except sqlglot.errors.ParseError:
        # sqlglot does not know every SQLite construct; let SQLite (behind the authorizer) decide.
        return None if text.lower().startswith(("select", "with")) and ";" not in text else \
            "Only a single SELECT (or WITH ... SELECT) statement is allowed."
    if len(statements) != 1:
        return "Only one statement per call is allowed."
    root = statements[0]
    if not isinstance(root, exp.Query):
        return f"Only read-only SELECT queries are allowed (got {root.key.upper()})."
    for node in root.walk():
        if isinstance(node, _WRITE_NODES):
            return f"Write/DDL operations are not allowed ({node.key.upper()})."
    return None


class SupplyChainDB:
    def __init__(self, path: Path | str | None = None, max_rows: int = 200, timeout_s: float = 5.0,
                 audit_log: Path | str | None = None):
        self.path = Path(path or DEFAULT_DB)
        if not self.path.exists():
            generate(self.path)
        self.max_rows, self.timeout_s = max_rows, timeout_s
        self.audit_log = Path(audit_log) if audit_log else None
        self.con = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
        # Read metadata BEFORE the authorizer is installed (it blocks PRAGMA).
        self.ddl: dict[str, str] = {}
        self.columns: dict[str, list[dict]] = {}
        self.foreign_keys: dict[str, list[dict]] = {}
        for name, sql in self.con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY rowid"):
            self.ddl[name] = sql
            self.columns[name] = [{"name": r[1], "type": r[2], "not_null": bool(r[3]), "primary_key": bool(r[5])}
                                  for r in self.con.execute(f'PRAGMA table_info("{name}")')]
            self.foreign_keys[name] = [{"column": r[3], "references": f"{r[2]}({r[4]})"}
                                       for r in self.con.execute(f'PRAGMA foreign_key_list("{name}")')]
        self.row_counts = {t: self.con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in self.ddl}
        self.con.set_authorizer(_authorizer)

    # ------------------------------------------------------------------ helpers
    def _run(self, sql: str, params: tuple = (), max_rows: int | None = None) -> dict:
        limit = min(max_rows or self.max_rows, 1000)
        deadline = time.monotonic() + self.timeout_s
        self.con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 2000)
        t0 = time.perf_counter()
        try:
            cur = self.con.execute(sql, params)
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchmany(limit + 1)
        finally:
            self.con.set_progress_handler(None, 0)
        truncated = len(rows) > limit
        return {"ok": True, "columns": cols, "rows": [list(r) for r in rows[:limit]],
                "row_count": min(len(rows), limit), "truncated": truncated,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1)}

    def _hint(self, message: str) -> str | None:
        m = re.search(r"no such (column|table): ([\w.]+)", message)
        if not m:
            return None
        kind, name = m.group(1), m.group(2).split(".")[-1]
        pool = list(self.ddl) if kind == "table" else sorted({c["name"] for cs in self.columns.values() for c in cs})
        close = difflib.get_close_matches(name, pool, n=3, cutoff=0.5)
        if kind == "column":
            where = {c: [t for t, cs in self.columns.items() if any(x["name"] == c for x in cs)] for c in close}
            return "Did you mean: " + ", ".join(f"{c} (in {', '.join(ts)})" for c, ts in where.items()) if close \
                else "Use describe_table to see the real column names."
        return f"Did you mean: {', '.join(close)}" if close else f"Tables are: {', '.join(self.ddl)}"

    def _table(self, table: str) -> str | None:
        return table if table in self.ddl else None

    def _audit(self, sql: str, result: dict) -> None:
        if self.audit_log:
            self.audit_log.parent.mkdir(parents=True, exist_ok=True)
            with self.audit_log.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": time.time(), "sql": sql, "ok": result.get("ok"),
                                    "rows": result.get("row_count"), "error": result.get("error")}) + "\n")

    # ------------------------------------------------------------------ tools
    def list_tables(self) -> dict:
        return {"tables": [{"table": t, "rows": self.row_counts[t], "description": TABLE_DOCS.get(t, "")}
                           for t in self.ddl]}

    def describe_table(self, table: str) -> dict:
        if not self._table(table):
            close = difflib.get_close_matches(table, list(self.ddl), n=3)
            return {"ok": False, "error": f"Unknown table '{table}'.", "hint": f"Did you mean: {close}"}
        return {"ok": True, "table": table, "description": TABLE_DOCS.get(table, ""), "rows": self.row_counts[table],
                "columns": self.columns[table], "foreign_keys": self.foreign_keys[table], "ddl": self.ddl[table]}

    def sample_rows(self, table: str, n: int = 5) -> dict:
        if not self._table(table):
            return self.describe_table(table)
        return self._run(f'SELECT * FROM "{table}" LIMIT ?', (max(1, min(int(n), 20)),))

    def distinct_values(self, table: str, column: str, limit: int = 25) -> dict:
        if not self._table(table):
            return self.describe_table(table)
        if not _IDENT.match(column) or column not in {c["name"] for c in self.columns[table]}:
            return {"ok": False, "error": f"Unknown column '{column}' in {table}.",
                    "hint": f"Columns: {[c['name'] for c in self.columns[table]]}"}
        res = self._run(f'SELECT "{column}" AS value, COUNT(*) AS n FROM "{table}" GROUP BY 1 ORDER BY 2 DESC LIMIT ?',
                        (max(1, min(int(limit), 100)),))
        res["distinct_total"] = self._run(f'SELECT COUNT(DISTINCT "{column}") FROM "{table}"')["rows"][0][0]
        return res

    def run_sql(self, sql: str, max_rows: int | None = None) -> dict:
        problem = check_sql(sql)
        if problem:
            result = {"ok": False, "error": problem}
        else:
            try:
                result = self._run(sql.strip().rstrip(";"), max_rows=max_rows)
            except sqlite3.Error as e:
                msg = str(e)
                if msg == "interrupted":
                    msg = f"Query exceeded the {self.timeout_s:.0f}s time limit; simplify it or add filters."
                elif "not authorized" in msg:
                    msg = "Not authorized: this server is read-only (SELECT only)."
                result = {"ok": False, "error": msg}
                hint = self._hint(msg)
                if hint:
                    result["hint"] = hint
        self._audit(sql, result)
        return result

    def schema_text(self) -> str:
        return "\n\n".join(self.ddl.values())

    def glossary(self) -> str:
        return GLOSSARY
