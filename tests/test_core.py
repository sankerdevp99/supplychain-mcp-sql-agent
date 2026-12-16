import json
import sqlite3
from pathlib import Path

import pytest

from scagent.agent import build_agent, verify_submission
from scagent.baseline import make_one_shot
from scagent.db import SupplyChainDB, check_sql
from scagent.llm import LLMResponse, ScriptedLLM, ToolCall
from scagent.mcp_client import MCPToolbox
from scagent.scoring import results_match
from scagent.server import build_server

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def db(tmp_path_factory):
    return SupplyChainDB(tmp_path_factory.mktemp("d") / "sc.db", timeout_s=1.0)


@pytest.fixture(scope="session")
def toolbox(db):
    tb = MCPToolbox.in_process(build_server(db))
    yield tb
    tb.close()


# ---------------------------------------------------------------- safety
@pytest.mark.parametrize("sql", ["DROP TABLE suppliers", "DELETE FROM suppliers", "UPDATE products SET is_active=0",
                                 "SELECT 1; DELETE FROM suppliers", "PRAGMA table_info(products)",
                                 "ATTACH DATABASE 'x.db' AS x", "INSERT INTO suppliers VALUES (1,2,3,4,5)",
                                 "CREATE TABLE t(x)", ""])
def test_writes_and_non_selects_are_rejected(db, sql):
    assert check_sql(sql) is not None
    assert db.run_sql(sql)["ok"] is False


def test_engine_level_authorizer_blocks_writes_even_without_checker(db):
    with pytest.raises(sqlite3.DatabaseError):
        db.con.execute("DELETE FROM suppliers")
    assert db.run_sql("SELECT COUNT(*) FROM suppliers")["rows"][0][0] == 12


def test_timeout_and_row_cap(db):
    r = db.run_sql("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c) SELECT COUNT(*) FROM c")
    assert r["ok"] is False and "time limit" in r["error"]
    r = db.run_sql("SELECT * FROM sales_order_lines", max_rows=50)
    assert r["ok"] and r["row_count"] == 50 and r["truncated"]


def test_error_hints_suggest_real_names(db):
    r = db.run_sql("SELECT quoted_lead_time FROM suppliers")
    assert "quoted_lead_time_days" in r["hint"]
    assert "suppliers" in db.run_sql("SELECT * FROM supplier")["hint"]


def test_metadata_tools(db):
    assert {t["table"] for t in db.list_tables()["tables"]} >= {"suppliers", "shipments", "sales_orders"}
    d = db.describe_table("purchase_orders")
    assert "'CX' cancelled" in d["ddl"] and any(fk["references"] == "suppliers(supplier_id)" for fk in d["foreign_keys"])
    dv = db.distinct_values("shipments", "carrier")
    assert dv["distinct_total"] > 5  # dirty spellings are present on purpose
    assert db.distinct_values("shipments", "bad; DROP")["ok"] is False


# ---------------------------------------------------------------- benchmark integrity + scoring
def test_every_gold_query_runs_and_returns_rows(db):
    qs = json.loads((ROOT / "benchmark" / "questions.json").read_text(encoding="utf-8"))
    assert len(qs) == 30 and len({q["id"] for q in qs}) == 30
    for q in qs:
        r = db.run_sql(q["sql"], max_rows=1000)
        assert r["ok"] and r["row_count"] > 0, q["id"]


def test_results_match_rules():
    gold = [["BLUEDART", 49.44], ["GATI", 40.74]]
    assert results_match(gold, [[40.7407, "gati", "x"], [49.4382, "BlueDart", "y"]])  # order, case, extra col
    assert not results_match(gold, [["BLUEDART", 4944.0], ["GATI", 4074.0]])  # wrong units
    assert not results_match(gold, gold[:1])
    assert results_match([[85.3]], [[85.32]]) and not results_match([[85.3]], [[86.0]])


# ---------------------------------------------------------------- MCP
def test_mcp_server_exposes_tools_and_resources(toolbox):
    names = {t["name"] for t in toolbox.list_tools()}
    assert names == {"list_tables", "describe_table", "sample_rows", "distinct_values", "run_sql", "get_glossary"}
    assert "CREATE TABLE suppliers" in toolbox.read_resource("schema://ddl")
    assert toolbox.call("run_sql", {"sql": "SELECT COUNT(*) AS n FROM warehouses"})["rows"] == [[5]]
    assert toolbox.call("run_sql", {"sql": "DROP TABLE suppliers"})["ok"] is False
    assert toolbox.call("describe_table", {"wrong_arg": 1})["ok"] is False  # schema validation error, not a crash


def test_mcp_over_stdio_subprocess(db):
    with MCPToolbox.stdio(str(db.path)) as tb:
        assert tb.call("run_sql", {"sql": "SELECT COUNT(*) FROM suppliers"})["rows"] == [[12]]


# ---------------------------------------------------------------- agent (scripted LLM, no network)
def _script(steps):
    """Replays a fixed list of tool-call turns."""
    it = iter(steps)

    def policy(history):
        calls = next(it)
        return LLMResponse(text="", tool_calls=[ToolCall(f"id{i}", n, a) for i, (n, a) in enumerate(calls)])
    return policy


def test_agent_repairs_after_verifier_feedback(toolbox):
    llm = ScriptedLLM(_script([
        [("distinct_values", {"table": "purchase_orders", "column": "status"})],
        [("submit_answer", {"sql": "SELECT COUNT(*) FROM purchase_orders WHERE status = 'OPEN' GROUP BY status",
                            "answer": "?"})],  # wrong code -> 0 rows -> verifier feedback
        [("submit_answer", {"sql": "SELECT COUNT(*) FROM purchase_orders WHERE status = 'OP'", "answer": "73"})],
    ]))
    out = build_agent(llm, toolbox)("How many purchase orders are open?")
    assert out["status"] == "verified" and out["attempts"] == 2
    assert "no rows" in out["submissions"][0]["problems"][0]
    assert out["preview"]["rows"] == [[73]] and llm.usage.calls == 3


def test_agent_gives_up_after_max_repairs(toolbox):
    bad = [("submit_answer", {"sql": "SELECT nope FROM suppliers", "answer": "?"})]
    out = build_agent(ScriptedLLM(_script([bad, bad, bad])), toolbox, max_repairs=2)("q")
    assert out["status"] == "unverified" and out["attempts"] == 3
    assert "no such column" in out["submissions"][0]["problems"][0]


def test_verifier_flags_all_null_columns(toolbox):
    problems, _ = verify_submission(toolbox, {"sql": "SELECT name, NULL AS x FROM suppliers"})
    assert problems and "NULL" in problems[0]


def test_one_shot_baseline(db):
    llm = ScriptedLLM(lambda h: None, json_fn=lambda p: {"sql": "SELECT 1"})
    assert make_one_shot(llm, db)("q")["sql"] == "SELECT 1"


def test_step_limit_fallback_is_never_marked_verified(toolbox):
    explore = [("run_sql", {"sql": "SELECT * FROM suppliers LIMIT 1"})]
    out = build_agent(ScriptedLLM(_script([explore] * 5)), toolbox, max_steps=4)("q")
    assert out["status"] == "step_limit" and out["steps_capped"] == 1
