"""Self-correcting SQL agent (LangGraph) that works only through MCP tools.

Graph:   prepare -> solve -> verify --ok--> END
                      ^         |
                      +--fix----+   (feedback returned as the result of `submit_answer`, at most `max_repairs` times)

- prepare: reads the schema and glossary from the MCP server (no LLM call; saves tokens and turns).
- solve:   Gemini tool-calling loop. Tools are discovered from the MCP server at start-up (list_tools) plus one
           local tool, `submit_answer`. The model explores values, tests queries with run_sql, and submits.
- verify:  deterministic checks on the submitted SQL, run again through MCP: it must execute, return rows
           (unless the model confirms an empty answer), have no all-NULL column, and not be a raw dump.
           Failures go back to the model as the tool result of its submit_answer call, so it can repair.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .llm import LLM, ToolCall  # noqa: F401  (ToolCall used in type hints)

SYSTEM_PROMPT = """You are a careful data analyst for a supply-chain company. You answer business questions by
writing SQLite queries against a read-only database that you reach through tools.

Database schema (commented DDL; the comments explain units and status codes):
{schema}

{glossary}
How to work:
- The schema above is complete. Before filtering on a text or status column, check the exact values with
  distinct_values; real data can contain inconsistent spellings of the same thing, which you must normalise.
- Test your query with run_sql and look at the result before answering. If a query fails, read the error and hint.
- Follow the glossary definitions exactly (status filters, paise to rupees, date arithmetic).
- Return exactly what the question asks for: the requested columns, one row per entity, no extra rows.
  Do not round values unless asked.
- Be efficient: you may call several tools in one turn (for example two distinct_values calls together).
  Most questions need 1-3 tool turns before submitting.
- Finish by calling submit_answer with the final SQL and a one-sentence answer. Your SQL will be re-run and checked.
"""

SUBMIT_TOOL = {
    "name": "submit_answer",
    "description": "Submit the final SQL query and a one-sentence answer. The SQL is re-run and checked; "
                   "if a check fails you get feedback and can resubmit.",
    "parameters": {"type": "object", "properties": {
        "sql": {"type": "string", "description": "The final SQLite SELECT query."},
        "answer": {"type": "string", "description": "One-sentence answer for a business user."},
        "confirm_empty": {"type": "boolean", "description": "Set true only if an empty result is truly correct."},
    }, "required": ["sql", "answer"]},
}


class SQLState(TypedDict, total=False):
    question: str
    submissions: list[dict]
    status: str


@dataclass
class Runtime:
    """Per-question mutable context kept outside the graph state (chat objects are not serializable)."""
    chat: object = None
    pending: list = field(default_factory=list)  # tool results owed to the model (incl. submit_answer)
    submit_call: ToolCall | None = None
    last_ok_sql: str | None = None
    trace: list = field(default_factory=list)
    steps_capped: int = 0


def _compact(result, max_rows: int = 30, max_chars: int = 6000):
    """Shrink tool results before returning them to the model."""
    if isinstance(result, dict) and isinstance(result.get("rows"), list) and len(result["rows"]) > max_rows:
        result = {**result, "rows": result["rows"][:max_rows], "note": f"showing {max_rows} of {result['row_count']} rows"}
    text = json.dumps(result, default=str)
    return result if len(text) <= max_chars else {"truncated_text": text[:max_chars]}


def verify_submission(toolbox, sub: dict) -> tuple[list[str], dict | None]:
    """Deterministic checks. Returns (problems, result)."""
    sql = (sub or {}).get("sql") or ""
    if not sql.strip():
        return ["No SQL was submitted."], None
    r = toolbox.call("run_sql", {"sql": sql, "max_rows": 1000})
    if not isinstance(r, dict) or not r.get("ok"):
        err = r.get("error") if isinstance(r, dict) else str(r)
        hint = r.get("hint") if isinstance(r, dict) else None
        return [f"The query failed: {err}" + (f" Hint: {hint}" if hint else "")], r
    problems = []
    if r["row_count"] == 0 and not sub.get("confirm_empty"):
        problems.append("The query returned no rows. Check filter values with distinct_values (exact spelling, "
                        "status codes, date format). If zero rows is truly correct, resubmit with confirm_empty=true.")
    elif r["row_count"]:
        null_cols = [c for i, c in enumerate(r["columns"]) if all(row[i] is None for row in r["rows"])]
        if null_cols:
            problems.append(f"Column(s) {null_cols} are NULL in every row; probably a wrong join, filter or column.")
    if r.get("truncated"):
        problems.append("The query returns more than 1000 rows; the question expects an aggregated or filtered result.")
    return problems, r


def build_agent(llm: LLM, toolbox, max_steps: int = 10, max_repairs: int = 2):
    """Returns `ask(question) -> dict`. The compiled LangGraph graph is attached as `ask.graph`."""
    schema = toolbox.read_resource("schema://ddl")
    glossary = toolbox.call("get_glossary", {})
    # Tools are discovered from the MCP server. list_tables / get_glossary are left out because their content
    # is already in the system prompt (prefetched once), which saves a turn on every question.
    tools = [t for t in toolbox.list_tools() if t["name"] not in {"get_glossary", "list_tables"}] + [SUBMIT_TOOL]
    system = SYSTEM_PROMPT.format(schema=schema, glossary=glossary)
    rt = Runtime()

    def solve(state: SQLState) -> dict:
        subs = list(state.get("submissions", []))
        if rt.chat is None:
            rt.chat = llm.start_chat(system, tools)
            resp = rt.chat.send_user(f"Question: {state['question']}")
        else:  # repair turn: the verifier's feedback is the result of the previous submit_answer call
            feedback = subs[-1]["problems"]
            rt.pending.append((rt.submit_call, {"accepted": False, "problems": feedback,
                                                "instruction": "Fix the query and call submit_answer again."}))
            resp = rt.chat.send_tool_results(rt.pending)
            rt.pending = []
        submission = None
        for step in range(max_steps):
            if not resp.tool_calls:
                resp = rt.chat.send_user("Call submit_answer with your final SQL and answer.")
                continue
            results = []
            for call in resp.tool_calls:
                if call.name == "submit_answer":
                    submission, rt.submit_call = dict(call.args), call
                    rt.trace.append({"tool": "submit_answer", "args": call.args})
                    continue
                out = toolbox.call(call.name, call.args)
                if call.name == "run_sql" and isinstance(out, dict) and out.get("ok"):
                    rt.last_ok_sql = call.args.get("sql")
                rt.trace.append({"tool": call.name, "args": call.args,
                                 "ok": out.get("ok", True) if isinstance(out, dict) else True,
                                 "error": out.get("error") if isinstance(out, dict) else None})
                left = max_steps - step - 1
                if left <= 2:
                    out = {"result": _compact(out), "budget": f"{left} tool turn(s) left: call submit_answer now."}
                else:
                    out = _compact(out)
                results.append((call, out))
            if submission is not None:
                rt.pending = results  # answered together with the verifier feedback if a repair is needed
                break
            resp = rt.chat.send_tool_results(results)
        if submission is None:
            rt.steps_capped += 1
            # The model's last turn is unanswered, so no repair turn is possible: verify once and stop.
            submission = {"sql": rt.last_ok_sql or "", "answer": "(step limit reached; last working query used)",
                          "capped": True}
        subs.append({**submission, "problems": []})
        return {"submissions": subs}

    def verify(state: SQLState) -> dict:
        subs = list(state["submissions"])
        problems, result = verify_submission(toolbox, subs[-1])
        subs[-1] = {**subs[-1], "problems": problems,
                    "preview": {"columns": result.get("columns"), "rows": result.get("rows", [])[:10],
                                "row_count": result.get("row_count")} if isinstance(result, dict) and result.get("ok") else None}
        if subs[-1].get("capped"):  # never call a fallback query "verified": it was not the model's answer
            return {"submissions": subs, "status": "step_limit"}
        status = "verified" if not problems else ("repair" if len(subs) <= max_repairs else "unverified")
        return {"submissions": subs, "status": status}

    g = StateGraph(SQLState)
    g.add_node("solve", solve)
    g.add_node("verify", verify)
    g.add_edge(START, "solve")
    g.add_edge("solve", "verify")
    g.add_conditional_edges("verify", lambda s: "solve" if s["status"] == "repair" else END, ["solve", END])
    graph = g.compile()

    def ask(question: str) -> dict:
        nonlocal rt
        rt = Runtime()
        calls0 = dict(toolbox.calls)
        u0 = llm.usage.as_dict()
        state = graph.invoke({"question": question, "submissions": []}, {"recursion_limit": 4 * (max_repairs + 2)})
        u1 = llm.usage.as_dict()
        subs = state["submissions"]
        final = subs[-1]
        return {
            "question": question, "status": state["status"], "sql": final.get("sql"), "answer": final.get("answer"),
            "preview": final.get("preview"), "attempts": len(subs), "first_sql": subs[0].get("sql"),
            "submissions": [{k: s.get(k) for k in ("sql", "problems")} for s in subs],
            "tool_calls": {k: toolbox.calls.get(k, 0) - calls0.get(k, 0) for k in toolbox.calls
                           if toolbox.calls.get(k, 0) - calls0.get(k, 0)},
            "steps_capped": rt.steps_capped, "trace": rt.trace,
            "llm": {k: (u1[k] - u0[k]) if isinstance(u1[k], (int, float)) else u1[k] for k in u1},
        }

    ask.graph = graph
    return ask
