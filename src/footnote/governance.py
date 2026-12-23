"""Column governance: what an agent's own SQL may do with each column, and what the data should look like.

The policy is enforced by the database engine's authorizer (see sqlguard), so there is no SQL spelling that reads a
denied column without tripping it: aliases, sub-queries, CTEs, joins, UNIONs, WHERE and ORDER BY clauses, expressions
over the column and `SELECT *` all reach the engine as column reads.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from importlib import resources
from typing import Any

import yaml

POLICIES = ("deny", "mask")
CHECKS = ("unique", "not_null", "accepted_values", "range", "relationship", "sql")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class GovernanceError(ValueError):
    """governance.yaml is malformed or names something the warehouse does not have."""


@dataclass(frozen=True)
class ColumnRule:
    table: str
    column: str
    classification: str
    policy: str
    reason: str

    @property
    def key(self) -> tuple[str, str]:
        return (self.table, self.column)

    @property
    def dotted(self) -> str:
        return f"{self.table}.{self.column}"


@dataclass(frozen=True)
class Policy:
    rules: dict[tuple[str, str], ColumnRule] = field(default_factory=dict)

    @property
    def deny(self) -> frozenset[tuple[str, str]]:
        return frozenset(k for k, r in self.rules.items() if r.policy == "deny")

    @property
    def mask(self) -> frozenset[tuple[str, str]]:
        return frozenset(k for k, r in self.rules.items() if r.policy == "mask")

    def rule(self, table: str, column: str) -> ColumnRule | None:
        return self.rules.get((table.lower(), column.lower()))

    def for_table(self, table: str) -> list[ColumnRule]:
        return [r for r in self.rules.values() if r.table == table.lower()]


@dataclass(frozen=True)
class Expectation:
    id: str
    table: str
    check: str
    column: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    reads: tuple[str, ...] = ()  # table.column strings this check depends on
    description: str = ""


@dataclass(frozen=True)
class Governance:
    policy: Policy
    expectations: tuple[Expectation, ...]


def load_governance(text: str | None = None) -> Governance:
    if text is None:
        text = resources.files("footnote").joinpath("data/governance.yaml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text) or {}
    rules: dict[tuple[str, str], ColumnRule] = {}
    for dotted, spec in (doc.get("columns") or {}).items():
        table, _, column = str(dotted).partition(".")
        if not (_IDENT.fullmatch(table) and _IDENT.fullmatch(column)):
            raise GovernanceError(f"column key {dotted!r} must look like table.column")
        if spec.get("policy") not in POLICIES:
            raise GovernanceError(f"{dotted}: policy must be one of {POLICIES}")
        r = ColumnRule(
            table.lower(),
            column.lower(),
            str(spec.get("classification", "")),
            spec["policy"],
            str(spec.get("reason", "")),
        )
        rules[r.key] = r
    seen: set[str] = set()
    exps: list[Expectation] = []
    for raw in doc.get("expectations") or []:
        eid = raw.get("id", "")
        if not _IDENT.fullmatch(str(eid)) or eid in seen:
            raise GovernanceError(f"expectation id {eid!r} must be a unique identifier")
        seen.add(eid)
        if raw.get("check") not in CHECKS:
            raise GovernanceError(f"{eid}: check must be one of {CHECKS}")
        table, col = (
            str(raw.get("table", "")).lower(),
            str(raw.get("column", "")).lower(),
        )
        if not _IDENT.fullmatch(table) or (raw["check"] != "sql" and not _IDENT.fullmatch(col)):
            raise GovernanceError(f"{eid}: needs a valid table and column")
        params = {k: v for k, v in raw.items() if k not in ("id", "table", "check", "column", "reads", "description")}
        if raw["check"] == "sql":
            if "violations_sql" not in params or not raw.get("reads"):
                raise GovernanceError(f"{eid}: a sql check needs violations_sql and reads")
            reads = tuple(str(x).lower() for x in raw["reads"])
        else:
            reads = (f"{table}.{col}",)
            if raw["check"] == "relationship":
                reads += (f"{str(params.get('to_table', '')).lower()}.{str(params.get('to_column', '')).lower()}",)
        exps.append(
            Expectation(
                eid,
                table,
                raw["check"],
                col,
                params,
                reads,
                str(raw.get("description", "")),
            )
        )
    return Governance(Policy(rules), tuple(exps))


def validate_against(conn: sqlite3.Connection, gov: Governance) -> list[str]:
    """Problems found when checking governance.yaml against the real warehouse (empty list means consistent)."""
    cols: dict[str, set[str]] = {}
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        cols[name.lower()] = {r[1].lower() for r in conn.execute(f'PRAGMA table_info("{name}")')}
    problems: list[str] = []
    for r in gov.policy.rules.values():
        if r.column not in cols.get(r.table, set()):
            problems.append(f"policy names {r.dotted}, which does not exist")
    for e in gov.expectations:
        for dotted in e.reads:
            t, _, c = dotted.partition(".")
            if c not in cols.get(t, set()):
                problems.append(f"expectation {e.id} reads {dotted}, which does not exist")
    return problems
