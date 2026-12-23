"""Column lineage and change impact, taken from the database engine's own compiler.

To find which columns a query depends on, the query is *prepared* (EXPLAIN, never executed) with an authorizer that
records every column read the engine reports. Because the engine resolves aliases, sub-queries, CTEs, joins and
`SELECT *` itself, there is no SQL parser here to get wrong. What it gives is the set of columns a query reads
anywhere (output, filters, joins), which is a superset of what can change its answer. It does not say how an output
column is derived from inputs.

`simulate_change` goes one step further: it applies a hypothetical incident to an in-memory copy of the warehouse
and re-runs every golden question, so the blast radius is measured, not guessed.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from .catalog import PARAM_RE, Metric
from .golden import bind, grade, load_golden

CHANGES = ("null_out", "drop_column", "rename_column")


def columns_read(conn: sqlite3.Connection, sql: str) -> set[tuple[str, str]]:
    """Every (table, column) the query reads, plus (table, '') for tables read without a named column."""
    seen: set[tuple[str, str]] = set()

    def auth(action: int, a1: Any = None, a2: Any = None, *_: Any) -> int:
        if action == sqlite3.SQLITE_READ and a1 and not str(a1).startswith("sqlite_"):
            seen.add((str(a1).lower(), str(a2 or "").lower()))
        return (
            sqlite3.SQLITE_OK
            if action
            in (
                sqlite3.SQLITE_SELECT,
                sqlite3.SQLITE_READ,
                sqlite3.SQLITE_FUNCTION,
                sqlite3.SQLITE_RECURSIVE,
            )
            else sqlite3.SQLITE_DENY
        )

    conn.set_authorizer(auth)
    try:
        names = set(PARAM_RE.findall(sql))
        conn.execute("EXPLAIN " + sql, dict.fromkeys(names)).fetchall()  # prepared, never run; parameters bound to NULL
    finally:
        conn.set_authorizer(None)
    return seen


def named(cols: set[tuple[str, str]]) -> list[str]:
    return sorted(f"{t}.{c}" for t, c in cols if c)


def metric_columns(conn: sqlite3.Connection, metrics: dict[str, Metric]) -> dict[str, list[str]]:
    return {n: named(columns_read(conn, m.sql)) for n, m in metrics.items()}


def readers_of(table: str, column: str, by_metric: dict[str, list[str]]) -> list[str]:
    key = f"{table.lower()}.{column.lower()}"
    return sorted(n for n, cols in by_metric.items() if key in cols)


def metric_lineage(conn: sqlite3.Connection, metric: Metric) -> dict[str, Any]:
    cols = columns_read(conn, metric.sql)
    by_table: dict[str, list[str]] = defaultdict(list)
    for t, c in sorted(cols):
        if c:
            by_table[t].append(c)
    tables = sorted({t for t, _ in cols})
    return {
        "metric": metric.name,
        "version": metric.version,
        "tables": tables,
        "columns_by_table": dict(by_table),
        "column_count": len(named(cols)),
    }


def _memory_copy(db_path: str | Path) -> sqlite3.Connection:
    src = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(":memory:")
    src.backup(dst)
    src.close()
    return dst


def _golden_values(conn: sqlite3.Connection, metrics: dict[str, Metric], questions: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for q in questions:
        m = metrics.get(q["metric"])
        if m is None:
            continue
        try:
            row = conn.execute(m.sql, bind(m, q["params"])).fetchone()
            out[q["id"]] = {"value": None if row is None else row[0]}
        except sqlite3.Error as e:
            out[q["id"]] = {"error": str(e)}
    return out


def simulate_change(
    db_path: str | Path,
    metrics: dict[str, Metric],
    table: str,
    column: str,
    change: str = "null_out",
) -> dict[str, Any]:
    """Apply a hypothetical incident to a throwaway copy and report which metrics change or break."""
    if change not in CHANGES:
        raise ValueError(f"change must be one of {CHANGES}")
    table, column = table.lower(), column.lower()
    questions = load_golden()["questions"]
    conn = _memory_copy(db_path)
    try:
        have = {r[1].lower() for r in conn.execute(f'PRAGMA table_info("{table}")')}
        if column not in have:
            raise LookupError(f"{table}.{column} does not exist")
        before = _golden_values(conn, metrics, questions)
        if change == "null_out" and any(r[1].lower() == column and r[5] for r in conn.execute(f'PRAGMA table_info("{table}")')):
            raise ValueError(f"{table}.{column} is a primary key and cannot be nulled; use drop_column or rename_column")
        if change == "null_out":
            conn.execute(f'UPDATE "{table}" SET "{column}" = NULL')
        elif change == "drop_column":
            conn.execute(f'ALTER TABLE "{table}" DROP COLUMN "{column}"')
        else:
            conn.execute(f'ALTER TABLE "{table}" RENAME COLUMN "{column}" TO "{column}_renamed"')
        after = _golden_values(conn, metrics, questions)
    except sqlite3.Error as e:
        raise ValueError(f"the simulated change itself failed in the engine: {e}") from e
    finally:
        conn.close()

    by_metric: dict[str, dict[str, Any]] = {}
    for q in questions:
        b, a = before.get(q["id"]), after.get(q["id"])
        if b is None or a is None:
            continue
        m = by_metric.setdefault(q["metric"], {"questions": 0, "changed": 0, "errors": 0, "example": None})
        m["questions"] += 1
        if "error" in a:
            m["errors"] += 1
            m["example"] = m["example"] or {
                "question": q["id"],
                "before": b.get("value"),
                "after": "error: " + a["error"],
            }
        elif "value" in b and not grade(a["value"], b["value"]):
            m["changed"] += 1
            m["example"] = m["example"] or {
                "question": q["id"],
                "before": b["value"],
                "after": a["value"],
            }
    affected = {n: v for n, v in by_metric.items() if v["changed"] or v["errors"]}
    return {
        "change": change,
        "target": f"{table}.{column}",
        "questions_checked": sum(v["questions"] for v in by_metric.values()),
        "metrics_affected": sorted(affected),
        "detail": affected,
        "unaffected_metrics": sorted(set(by_metric) - set(affected)),
    }
