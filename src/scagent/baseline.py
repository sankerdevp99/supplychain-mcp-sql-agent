"""One-shot text-to-SQL baseline: the same schema and glossary in the prompt, one LLM call, no tools,
no execution feedback, no repair. This isolates what the agentic loop adds."""
from __future__ import annotations

from .db import SupplyChainDB
from .llm import LLM

ONE_SHOT_PROMPT = """You translate business questions into a single SQLite query.

Database schema (commented DDL; the comments explain units and status codes):
{schema}

{glossary}
Rules: return exactly the columns the question asks for, one row per entity, no extra rows; do not round unless
asked. Reply with JSON only: {{"sql": "<one SQLite SELECT query>"}}"""


def make_one_shot(llm: LLM, db: SupplyChainDB):
    system = ONE_SHOT_PROMPT.format(schema=db.schema_text(), glossary=db.glossary())

    def ask(question: str) -> dict:
        u0 = llm.usage.as_dict()
        out = llm.generate_json(system, f"Question: {question}")
        u1 = llm.usage.as_dict()
        sql = out.get("sql", "") if isinstance(out, dict) else ""
        return {"question": question, "sql": sql, "attempts": 1,
                "llm": {k: (u1[k] - u0[k]) if isinstance(u1[k], (int, float)) else u1[k] for k in u1}}

    return ask
