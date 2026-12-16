"""Ask the agent a question from the command line and watch it work.

    python -m scagent.ask "Which carrier has the worst on-time delivery rate?"
"""
from __future__ import annotations

import argparse
import sys

from .agent import build_agent
from .llm import GeminiLLM
from .mcp_client import MCPToolbox


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("question")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    llm = GeminiLLM()
    with MCPToolbox.stdio() as tb:
        out = build_agent(llm, tb)(a.question)
    for step in out["trace"]:
        args = step["args"].get("sql") or step["args"]
        flag = "" if step.get("ok", True) else f"  -> ERROR {step.get('error')}"
        print(f"  [{step['tool']}] {args}{flag}")
    for i, s in enumerate(out["submissions"], 1):
        if s["problems"]:
            print(f"  [verifier] attempt {i} rejected: {s['problems']}")
    print(f"\nStatus: {out['status']} after {out['attempts']} submission(s)\nSQL:\n{out['sql']}\n")
    p = out.get("preview")
    if p:
        print(" | ".join(p["columns"]))
        for row in p["rows"]:
            print(" | ".join(str(v) for v in row))
    print(f"\nAnswer: {out['answer']}")
    print(f"LLM: {out['llm']['calls']} calls, {out['llm']['input_tokens']:,} in / {out['llm']['output_tokens']:,} out tokens")


if __name__ == "__main__":
    main()
