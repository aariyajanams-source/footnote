"""Detects metric definitions that may have gone stale.

The signal: recent analyst queries for a metric consistently carry a filter that the catalog's
canonical SQL lacks. That usually means the business rule changed and the catalog did not.
This is a heuristic over WHERE-clause conjuncts. It can miss rule changes that are not plain
predicates, and it will misread queries that inline literals instead of using the same parameters.
Its output is evidence for a human, never an automatic change.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, timedelta
from typing import Any

_TOKEN = re.compile(r"\(|\)|'[^']*'|\w+|[^\s\w()']+")
_STOP_KEYWORDS = {"group", "order", "limit", "having", "union", "window"}


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower()).replace("( ", "(").replace(" )", ")")


def _collapse(text: str) -> str:
    """Whitespace-collapsed original text. Case is kept: SQLite string comparison is case-sensitive."""
    return re.sub(r"\s+", " ", text.strip())


def conjuncts(sql: str) -> list[str]:
    """Top-level AND-separated predicates of the main WHERE clause, normalized for comparison."""
    return [n for n, _ in conjunct_pairs(sql)]


def conjunct_pairs(sql: str) -> list[tuple[str, str]]:
    """(normalized, original-case) pairs of the main WHERE clause's top-level predicates."""
    tokens = [(m.group(), m.start(), m.end()) for m in _TOKEN.finditer(sql)]
    depth, where_at = 0, None
    for i, (tok, _, _) in enumerate(tokens):
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth == 0 and tok.lower() == "where":
            where_at = i
            break
    if where_at is None:
        return []
    parts, start, depth, in_between = [], tokens[where_at][2], 0, False
    end_pos = len(sql)
    for tok, s, e in tokens[where_at + 1 :]:
        low = tok.lower()
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth == 0 and low in _STOP_KEYWORDS:
            end_pos = s
            break
        elif depth == 0 and low == "between":
            in_between = True
        elif depth == 0 and low == "and":
            if in_between:
                in_between = False
            else:
                parts.append(sql[start:s])
                start = e
    parts.append(sql[start:end_pos])
    return [(_normalize(p), _collapse(p)) for p in parts if p.strip()]


def inject_predicates(sql: str, predicates: list[str]) -> str | None:
    """Add predicates right after the first top-level WHERE. Returns None if there is no such clause."""
    tokens = [(m.group(), m.start(), m.end()) for m in _TOKEN.finditer(sql)]
    depth = 0
    for tok, _, e in tokens:
        if tok == "(":
            depth += 1
        elif tok == ")":
            depth -= 1
        elif depth == 0 and tok.lower() == "where":
            extra = " AND ".join(predicates)
            return f"{sql[:e]} {extra} AND{sql[e:]}"
    return None


def analyse(
    metric_name: str,
    canonical_sql: str,
    log: list[dict[str, Any]],
    window_days: int = 90,
    min_entries: int = 3,
    min_share: float = 0.5,
) -> dict[str, Any]:
    entries = [e for e in log if e["metric"] == metric_name]
    if not entries:
        return {
            "recent_queries": 0,
            "candidates_missing_from_catalog": [],
            "note": "no logged queries for this metric",
        }
    latest = max(date.fromisoformat(e["ts"]) for e in entries)
    cutoff = (latest - timedelta(days=window_days)).isoformat()
    recent = [e for e in entries if e["ts"] >= cutoff]
    canon = set(conjuncts(canonical_sql))
    counts: Counter[str] = Counter()
    original: dict[str, str] = {}
    for e in recent:
        pairs = conjunct_pairs(e["sql"])
        original.update({n: o for n, o in pairs if n not in original})
        counts.update({n for n, _ in pairs})
    candidates = []
    for pred, c in counts.most_common():
        share = c / len(recent)
        if pred not in canon and c >= min_entries and share >= min_share:
            first_seen = min(e["ts"] for e in recent if pred in set(conjuncts(e["sql"])))
            candidates.append(
                {
                    "predicate": original[pred],
                    "queries_with_it": c,
                    "share_of_recent": round(share, 2),
                    "first_seen_in_window": first_seen,
                }
            )
    return {
        "recent_queries": len(recent),
        "window_start": cutoff,
        "window_end": latest.isoformat(),
        "candidates_missing_from_catalog": candidates,
    }
