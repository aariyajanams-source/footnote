"""Proposed metric changes and the human approval gate.

An agent may PROPOSE a new definition. Only a person, through the CLI, may approve one. The MCP server
exposes no approve tool, and a test asserts that. Approval is gated on an impact report: the new SQL is
run against the golden parameter sets and compared with the current definition.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .catalog import Metric, sql_placeholders
from .golden import bind, grade, load_golden
from .sqlguard import GuardError, run_readonly


class ProposalError(Exception):
    def __init__(self, category: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.category, self.message, self.hint = category, message, hint


def _norm(sql: str) -> str:
    return re.sub(r"\s+", " ", sql.strip().lower())


def _load(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


def _save(path: Path, items: list[dict[str, Any]]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def list_proposals(path: Path, status: str | None = None) -> list[dict[str, Any]]:
    return [p for p in _load(path) if status is None or p["status"] == status]


def get_proposal(path: Path, pid: str) -> dict[str, Any]:
    for p in _load(path):
        if p["id"] == pid:
            return p
    raise ProposalError("NotFound", f"no proposal {pid!r}", "Use list_proposals to see ids.")


def create_proposal(
    path: Path,
    db: Path,
    metric: Metric,
    new_sql: str,
    reason: str,
    evidence: dict[str, Any] | None = None,
    created_by: str = "agent",
) -> dict[str, Any]:
    if not reason or len(reason.strip()) < 10:
        raise ProposalError("ValidationError", "reason must explain the change (at least 10 characters)")
    if _norm(new_sql) == _norm(metric.sql):
        raise ProposalError("ValidationError", "new_sql is identical to the current definition")
    used = sql_placeholders(new_sql)
    if used != set(metric.params):
        raise ProposalError(
            "ValidationError",
            f"new_sql placeholders {sorted(used)} must equal the metric's params {sorted(metric.params)}",
            "Keep the same :named parameters; add filters, do not rename inputs.",
        )
    try:
        run_readonly(db, "SELECT 1")  # database reachable
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            conn.execute("EXPLAIN " + new_sql, {p: None for p in metric.params})
        finally:
            conn.close()
    except sqlite3.Error as e:
        raise ProposalError("SqlError", f"new_sql does not compile: {e}") from e
    items = _load(path)
    for p in items:
        if p["status"] == "pending" and p["metric"] == metric.name and _norm(p["new_sql"]) == _norm(new_sql):
            return p  # idempotent: the same proposal is not filed twice
    proposal = {
        "id": f"p{len(items) + 1:03d}",
        "metric": metric.name,
        "base_version": metric.version,
        "new_sql": new_sql.strip(),
        "reason": reason.strip(),
        "evidence": evidence or {},
        "status": "pending",
        "created_by": created_by,
        "created_at": _now(),
        "decided_by": None,
        "decided_at": None,
        "decision_note": None,
    }
    items.append(proposal)
    _save(path, items)
    return proposal


def impact(db: Path, metric: Metric, new_sql: str) -> dict[str, Any]:
    """Run old and new SQL over the golden parameter sets for this metric."""
    rows, errors = [], []
    for q in load_golden()["questions"]:
        if q["metric"] != metric.name:
            continue
        params = bind(metric, q["params"])
        try:
            old = run_readonly(db, metric.sql, params).rows[0]
            new = run_readonly(db, new_sql, params).rows[0]
        except (GuardError, IndexError) as e:
            errors.append({"question": q["id"], "error": getattr(e, "message", str(e))})
            continue
        ov, nv = next(iter(old.values())), next(iter(new.values()))
        rows.append(
            {
                "question": q["id"],
                "params": {k: v for k, v in q["params"].items() if v is not None},
                "current": ov,
                "proposed": nv,
                "changed": not grade(nv, ov),
            }
        )
    return {
        "probes": len(rows),
        "changed": sum(r["changed"] for r in rows),
        "errors": errors,
        "rows": rows,
    }


def _decide(path: Path, pid: str, status: str, who: str, note: str | None) -> dict[str, Any]:
    items = _load(path)
    for p in items:
        if p["id"] == pid:
            if p["status"] != "pending":
                raise ProposalError("Conflict", f"proposal {pid} is already {p['status']}")
            p.update(
                {
                    "status": status,
                    "decided_by": who,
                    "decided_at": _now(),
                    "decision_note": note,
                }
            )
            _save(path, items)
            return p
    raise ProposalError("NotFound", f"no proposal {pid!r}")


def reject(path: Path, pid: str, who: str, note: str | None = None) -> dict[str, Any]:
    if not who.strip():
        raise ProposalError("ValidationError", "a named person must reject a proposal")
    return _decide(path, pid, "rejected", who, note)


def approve(
    proposals_path: Path,
    overlay_path: Path,
    db: Path,
    metric: Metric,
    pid: str,
    who: str,
    accept_diff: bool = False,
    note: str | None = None,
) -> dict[str, Any]:
    if not who.strip():
        raise ProposalError("ValidationError", "a named person must approve a proposal")
    p = get_proposal(proposals_path, pid)
    if p["status"] != "pending":
        raise ProposalError("Conflict", f"proposal {pid} is already {p['status']}")
    if p["metric"] != metric.name:
        raise ProposalError("ValidationError", "metric mismatch")
    if p["base_version"] != metric.version:
        raise ProposalError(
            "Conflict",
            f"proposal was written against v{p['base_version']} but the metric is now "
            f"v{metric.version}; re-propose against the current version",
        )
    report = impact(db, metric, p["new_sql"])
    if report["errors"]:
        raise ProposalError(
            "GateFailed",
            f"new SQL fails on {len(report['errors'])} probe(s): {report['errors'][0]['error']}",
        )
    if report["changed"] and not accept_diff:
        raise ProposalError(
            "GateFailed",
            f"the new SQL changes the answer on {report['changed']} of {report['probes']} probes; "
            "review the impact report, then re-run with --accept-diff",
        )
    overlay = yaml.safe_load(overlay_path.read_text(encoding="utf-8")) if overlay_path.exists() else {}
    overlay = overlay or {}
    version = metric.version + 1
    overlay.setdefault(metric.name, []).append(
        {
            "version": version,
            "sql": p["new_sql"],
            "proposal_id": pid,
            "approved_by": who,
            "approved_at": _now(),
            "reason": p["reason"],
            "answers_changed_on": f"{report['changed']}/{report['probes']} probes",
        }
    )
    tmp = overlay_path.with_suffix(".tmp")
    tmp.write_text(yaml.safe_dump(overlay, sort_keys=False, width=110), encoding="utf-8")
    os.replace(tmp, overlay_path)
    _decide(proposals_path, pid, "approved", who, note)
    return {
        "metric": metric.name,
        "new_version": version,
        "impact": {k: report[k] for k in ("probes", "changed")},
    }
