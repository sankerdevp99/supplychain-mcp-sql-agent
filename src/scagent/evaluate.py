"""Benchmark: execution accuracy of the one-shot baseline vs the self-correcting MCP agent.

    python -m scagent.evaluate                       # both conditions, all 30 questions, agent over stdio MCP
    python -m scagent.evaluate --conditions agent --ids H01 H02

Each answered question is appended to results/runs/<condition>.jsonl, so an interrupted run resumes where it
stopped (and cached LLM responses replay for free). Writes results/summary.md and results/failures.md.
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import sys
from pathlib import Path

from .db import SupplyChainDB
from .scoring import results_match

PRICES = {"gemini-3.5-flash": (0.75, 3.75), "gemini-3.5-flash-lite": (0.30, 2.50)}  # USD per 1M in / out tokens
LEVELS = ["easy", "medium", "hard"]


def load_questions(path: str | Path = "benchmark/questions.json") -> list[dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def score(db: SupplyChainDB, gold_sql: str, pred_sql: str | None) -> tuple[bool, str]:
    gold = db.run_sql(gold_sql, max_rows=1000)
    if not pred_sql:
        return False, "no SQL"
    pred = db.run_sql(pred_sql, max_rows=1000)
    if not pred.get("ok"):
        return False, f"error: {pred.get('error')}"
    if results_match(gold["rows"], pred["rows"]):
        return True, "match"
    return False, f"mismatch: gold {gold['row_count']} rows {gold['rows'][:3]} vs pred {pred['row_count']} rows {pred['rows'][:3]}"


def run_condition(cond: str, questions: list[dict], out: Path, db: SupplyChainDB, transport: str) -> list[dict]:
    path = out / "runs" / f"{cond}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    done = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            done[rec["id"]] = rec
    todo = [q for q in questions if q["id"] not in done]
    if todo:
        from .llm import GeminiLLM

        llm = GeminiLLM()
        toolbox = None
        if cond == "one_shot":
            from .baseline import make_one_shot
            ask = make_one_shot(llm, db)
        else:
            from .agent import build_agent
            from .mcp_client import MCPToolbox
            from .server import build_server
            toolbox = MCPToolbox.stdio() if transport == "stdio" else MCPToolbox.in_process(build_server())
            ask = build_agent(llm, toolbox)
        try:
            for q in todo:
                res = ask(q["question"])
                ok, why = score(db, q["sql"], res.get("sql"))
                rec = {"id": q["id"], "difficulty": q["difficulty"], "correct": ok, "why": why, **res,
                       "model": llm.model}
                if cond != "one_shot":
                    rec["first_correct"] = ok if res["attempts"] == 1 else score(db, q["sql"], res["first_sql"])[0]
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, default=str) + "\n")
                done[q["id"]] = rec
                print(f"[{cond}] {q['id']} {'OK ' if ok else 'BAD'} attempts={res['attempts']} "
                      f"llm_calls={res['llm']['calls']} {'' if ok else why[:120]}", flush=True)
        finally:
            if toolbox:
                toolbox.close()
    return [done[q["id"]] for q in questions if q["id"] in done]


def _acc(recs: list[dict], key: str = "correct") -> str:
    return f"{sum(r[key] for r in recs)}/{len(recs)} ({100 * sum(r[key] for r in recs) / len(recs):.0f}%)" if recs else "-"


def summarize(results: dict[str, list[dict]], out: Path) -> str:
    cols = []
    if "one_shot" in results:
        cols.append(("One-shot (no tools)", results["one_shot"], "correct"))
    if "agent" in results:
        cols.append(("Agent, first submission", results["agent"], "first_correct"))
        cols.append(("Agent, after verify+repair", results["agent"], "correct"))
    lines = ["| Questions | " + " | ".join(c[0] for c in cols) + " |", "|---" * (len(cols) + 1) + "|"]
    for lvl in LEVELS + ["all"]:
        row = [_acc([r for r in recs if lvl == "all" or r["difficulty"] == lvl], key) for _, recs, key in cols]
        lines.append(f"| {lvl.capitalize() if lvl != 'all' else '**All**'} | " + " | ".join(row) + " |")

    notes = []
    for cond, recs in results.items():
        if not recs:
            continue
        model = recs[0].get("model", "gemini-3.5-flash")
        pin, pout = PRICES.get(model, PRICES["gemini-3.5-flash"])
        calls = [r["llm"]["calls"] for r in recs]
        tin = [r["llm"]["input_tokens"] for r in recs]
        tout = [r["llm"]["output_tokens"] for r in recs]
        lat = [r["llm"]["latency_s"] for r in recs]
        cost = (sum(tin) * pin + sum(tout) * pout) / 1e6
        notes.append(f"- **{cond}** ({model}): {st.mean(calls):.1f} LLM calls/question, "
                     f"{st.mean(tin):,.0f} input + {st.mean(tout):,.0f} output tokens/question, "
                     f"{st.mean(lat):.1f}s model latency/question, about ${cost:.2f} for {len(recs)} questions")
        if cond == "agent":
            repaired = [r for r in recs if r["attempts"] > 1]
            fixed = [r for r in repaired if r["correct"] and not r["first_correct"]]
            broke = [r for r in repaired if r["first_correct"] and not r["correct"]]
            tools: dict[str, int] = {}
            for r in recs:
                for k, v in r.get("tool_calls", {}).items():
                    tools[k] = tools.get(k, 0) + v
            notes.append(f"- **agent verification**: {len(repaired)} questions failed a check and were resubmitted; "
                         f"{len(fixed)} went from wrong to right, {len(broke)} from right to wrong; "
                         f"{sum(r['status'] == 'verified' for r in recs)}/{len(recs)} passed all checks; "
                         f"step cap hit {sum(r.get('steps_capped', 0) for r in recs)} times")
            notes.append("- **agent tool calls (total, including verifier re-runs)**: "
                         + ", ".join(f"{k} {v}" for k, v in sorted(tools.items(), key=lambda x: -x[1])))
    md = ("# Benchmark results\n\n30 questions (10 easy, 12 medium, 8 hard) over the supply-chain database. "
          "Execution accuracy: the predicted query must return the same rows as the hand-written gold query.\n\n"
          + "\n".join(lines) + "\n\n" + "\n".join(notes) + "\n")
    (out / "summary.md").write_text(md, encoding="utf-8")

    fl = ["# Failures\n"]
    for cond, recs in results.items():
        for r in recs:
            if not r["correct"]:
                fl.append(f"## {cond} / {r['id']} ({r['difficulty']})\n\n**Q:** {r['question']}\n\n"
                          f"```sql\n{r.get('sql')}\n```\n\n{r['why']}\n")
    (out / "failures.md").write_text("\n".join(fl), encoding="utf-8")
    return md


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--conditions", nargs="+", default=["one_shot", "agent"], choices=["one_shot", "agent"])
    ap.add_argument("--ids", nargs="*", help="only these question ids")
    ap.add_argument("--transport", default="stdio", choices=["stdio", "inprocess"])
    ap.add_argument("--out", default="results")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    qs = load_questions()
    if a.ids:
        qs = [q for q in qs if q["id"] in set(a.ids)]
    out = Path(a.out)
    db = SupplyChainDB()
    from .llm import DailyQuotaExceeded

    results = {}
    try:
        for c in a.conditions:
            results[c] = run_condition(c, qs, out, db, a.transport)
    except DailyQuotaExceeded as e:
        print(f"\nStopped: Gemini daily quota reached ({e}). Re-run the same command later to resume.")
        sys.exit(2)
    print(summarize(results, out))


if __name__ == "__main__":
    main()
