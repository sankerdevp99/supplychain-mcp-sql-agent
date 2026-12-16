"""Execution-accuracy scoring: does the predicted query return the same answer as the gold query?

Lenient where a human reviewer would be lenient, strict where the answer changes:
- column order and extra columns are ignored (each gold column must match some predicted column);
- row order is ignored (top-N questions still need the same N rows);
- numbers match within rel 1e-3 or abs 0.051 (so 85.32 and 85.3 match; paise vs rupees does not);
- text is compared trimmed and case-insensitively ('BLUEDART' == 'BlueDart').
"""
from __future__ import annotations

import itertools
import math


def _norm(v):
    if v is None:
        return None
    if isinstance(v, (bool, int, float)):
        return float(v)
    s = str(v).strip()
    try:
        return float(s)
    except ValueError:
        return s.casefold()


def _eq(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return math.isclose(a, b, rel_tol=1e-3, abs_tol=0.051)
    return a == b


def _key(v):
    return (0, 0.0, "") if v is None else (1, v, "") if isinstance(v, float) else (2, 0.0, v)


def _column_matches(g: list, p: list) -> bool:
    return all(_eq(a, b) for a, b in zip(sorted(g, key=_key), sorted(p, key=_key)))


def _rows_match(G: list, P: list, mapping: tuple) -> bool:
    used = [False] * len(P)
    for g in G:
        for j, p in enumerate(P):
            if not used[j] and all(_eq(g[i], p[m]) for i, m in enumerate(mapping)):
                used[j] = True
                break
        else:
            return False
    return True


def results_match(gold_rows: list[list], pred_rows: list[list]) -> bool:
    if len(gold_rows) != len(pred_rows):
        return False
    if not gold_rows:
        return True
    G = [[_norm(v) for v in r] for r in gold_rows]
    P = [[_norm(v) for v in r] for r in pred_rows]
    k, m = len(G[0]), len(P[0])
    if m < k:
        return False
    candidates = [[j for j in range(m) if _column_matches([r[i] for r in G], [r[j] for r in P])] for i in range(k)]
    if any(not c for c in candidates):
        return False
    for mapping in itertools.product(*candidates):
        if len(set(mapping)) == k and _rows_match(G, P, mapping):
            return True
    return False
