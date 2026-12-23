"""Declarative data-quality checks, run read-only, with the metrics each failure puts at risk."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from .governance import Expectation, Governance


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _violations_sql(e: Expectation) -> tuple[str, tuple[Any, ...]]:
    t, c = _q(e.table), _q(e.column)
    p = e.params
    if e.check == "unique":
        return (
            f"SELECT COUNT(*) FROM (SELECT {c} FROM {t} GROUP BY {c} HAVING COUNT(*) > 1)",
            (),
        )
    if e.check == "not_null":
        return f"SELECT COUNT(*) FROM {t} WHERE {c} IS NULL", ()
    if e.check == "accepted_values":
        vals = list(p["values"])
        marks = ",".join("?" for _ in vals)
        return (
            f"SELECT COUNT(*) FROM {t} WHERE {c} IS NULL OR {c} NOT IN ({marks})",
            tuple(vals),
        )
    if e.check == "range":
        conds, args = [], []
        if "min" in p:
            conds.append(f"{c} < ?")
            args.append(p["min"])
        if "max" in p:
            conds.append(f"{c} > ?")
            args.append(p["max"])
        return f"SELECT COUNT(*) FROM {t} WHERE {c} IS NULL OR " + " OR ".join(conds or ["0"]), tuple(args)
    if e.check == "relationship":
        pt, pc = _q(str(p["to_table"])), _q(str(p["to_column"]))
        return (
            f"SELECT COUNT(*) FROM {t} WHERE {c} IS NOT NULL AND {c} NOT IN (SELECT {pc} FROM {pt})",
            (),
        )
    return str(p["violations_sql"]), ()


def _missing(conn: sqlite3.Connection, e: Expectation) -> str:
    for dotted in e.reads:
        t, _, c = dotted.partition(".")
        have = {r[1].lower() for r in conn.execute(f"PRAGMA table_info({_q(t)})")}
        if c not in have:
            return dotted
    return ""


def run_checks(
    db: str | Path | sqlite3.Connection,
    gov: Governance,
    table: str | None = None,
    metric_columns: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    own = not isinstance(db, sqlite3.Connection)
    conn = sqlite3.connect(f"file:{Path(str(db)).as_posix()}?mode=ro", uri=True) if own else db
    results = []
    try:
        for e in gov.expectations:
            if table and e.table != table.lower():
                continue
            sql, args = _violations_sql(e)
            missing = _missing(conn, e)
            try:
                if missing:  # SQLite treats an unknown "quoted" name as a string literal, so a typo would silently pass
                    raise sqlite3.OperationalError(f"{missing} does not exist in the warehouse")
                n = int(conn.execute(sql, args).fetchone()[0])
                status, err = ("pass" if n == 0 else "fail"), ""
            except sqlite3.Error as ex:
                n, status, err = -1, "error", str(ex)
            affected: list[str] = []
            if status != "pass" and metric_columns:
                affected = sorted(m for m, cols in metric_columns.items() if set(cols) & set(e.reads))
            row = {
                "id": e.id,
                "table": e.table,
                "check": e.check,
                "column": e.column or None,
                "status": status,
                "violations": n,
            }
            if e.description:
                row["description"] = e.description
            if err:
                row["error"] = err
            if affected:
                row["metrics_at_risk"] = affected
            results.append(row)
    finally:
        if own:
            conn.close()
    results.sort(key=lambda r: (r["status"] == "pass", r["id"]))
    failing = [r for r in results if r["status"] != "pass"]
    return {
        "checked": len(results),
        "passing": len(results) - len(failing),
        "failing": len(failing),
        "metrics_at_risk": sorted({m for r in failing for m in r.get("metrics_at_risk", [])}),
        "results": results,
    }
