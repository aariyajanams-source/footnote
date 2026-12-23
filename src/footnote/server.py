"""The MCP server. Tools return structured dicts; expected failures come back as {"ok": false, "error": ...}
with a stable category and a hint, so an agent can recover instead of seeing a stack trace."""

from __future__ import annotations

import difflib
import functools
import inspect
import re
import sqlite3
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import freshness, golden, governance, lineage, proposals, quality, querylog
from .catalog import DATE_RE, Metric, MetricIndex, load_catalog
from .sqlguard import GuardError, run_readonly
from .state import Paths, resolve_home
from .traces import TraceWriter

INSTRUCTIONS = """\
Footnote for analytics questions. Work down this ladder and stop as soon as you can answer:
1. search_metrics(query)            find candidate metrics (cheap: names and one-line descriptions).
2. get_metric(name)                 read the definition and its business RULES before writing any SQL.
3. run_metric(name, params)         run the vetted SQL. Prefer this over writing your own.
4. get_example_sql(metric)          see how analysts actually query it, when you must adapt the SQL.
5. run_query(sql)                   read-only SQL, last resort. list_tables/describe_table give exact names.
If a definition looks out of date, check_metric_freshness(name) and propose_metric_update(...).
A person approves proposals; you cannot. Never present a number without saying which metric and version it used.
get_metric also returns trust signals (owner, last verified, failing data-quality checks): read them before relying on a number.
Governance: some columns are restricted (denied) or masked (read as NULL); describe_table shows which. Do not route around it.
Change and incident questions: get_lineage(metric) for what a metric reads; impact_of_change(table, column) for what breaks if
a column goes bad; check_data_quality() for the current state of the data.
"""


class ToolFailure(Exception):
    def __init__(
        self,
        category: str,
        message: str,
        hint: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.category, self.message, self.hint, self.extra = (
            category,
            message,
            hint,
            extra or {},
        )


def _err(e: ToolFailure | GuardError | proposals.ProposalError) -> dict[str, Any]:
    out = {"category": e.category, "message": e.message, "hint": e.hint}
    out.update(getattr(e, "extra", {}))
    return {"ok": False, "error": out}


class Runtime:
    """Holds paths and the catalog; reloads the catalog when an approved overlay appears."""

    def __init__(self, home: str | Path | None = None) -> None:
        self.paths = Paths(resolve_home(home))
        self._mtime: float | None = None
        self._metrics: dict[str, Metric] = {}
        self._index: MetricIndex | None = None
        self.gov = governance.load_governance()
        self._lineage: tuple[tuple[float, ...], dict[str, list[str]]] | None = None
        self._quality: tuple[tuple[float, ...], dict[str, Any]] | None = None
        self.metrics  # noqa: B018 - eager load surfaces catalog errors at startup

    @property
    def metrics(self) -> dict[str, Metric]:
        ov = self.paths.overlay
        mtime = ov.stat().st_mtime_ns if ov.exists() else 0
        if self._index is None or mtime != self._mtime:
            self._metrics = load_catalog(ov)
            self._index = MetricIndex(self._metrics)
            self._mtime = mtime
        return self._metrics

    @property
    def index(self) -> MetricIndex:
        self.metrics  # noqa: B018
        assert self._index is not None
        return self._index

    def metric_columns(self) -> dict[str, list[str]]:
        """table.column lists each metric reads, cached until the warehouse file or the catalog changes."""
        db = self.need_db()
        stamp = self._stamp()
        if self._lineage is None or self._lineage[0] != stamp:
            conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            try:
                self._lineage = (stamp, lineage.metric_columns(conn, self.metrics))
            finally:
                conn.close()
        return self._lineage[1]

    def _stamp(self) -> tuple[float, ...]:
        """Changes whenever the warehouse or the catalog overlay changes, including writes still sitting in a WAL file."""
        db = self.need_db()
        parts: list[float] = []
        for f in (db, db.with_name(db.name + "-wal"), self.paths.overlay):
            st = f.stat() if f.exists() else None
            parts += [st.st_mtime_ns, st.st_size] if st else [0, 0]
        return tuple(parts)

    def quality_report(self) -> dict[str, Any]:
        """All declared checks, cached until the warehouse file or catalog changes (checks scan tables; get_metric is hot)."""
        db = self.need_db()
        stamp = self._stamp()
        if self._quality is None or self._quality[0] != stamp:
            self._quality = (stamp, quality.run_checks(db, self.gov, metric_columns=self.metric_columns()))
        return self._quality[1]

    def version_label(self) -> str:
        return ",".join(f"{m.name}@v{m.version}" for m in self.metrics.values() if m.version > 1) or "base"

    def need_db(self) -> Path:
        if not self.paths.db.exists():
            raise ToolFailure(
                "SourceUnavailable",
                f"warehouse not found at {self.paths.db}",
                "Run `footnote seed` once to create the demo warehouse.",
            )
        return self.paths.db

    def metric(self, name: str) -> Metric:
        try:
            return self.metrics[name]
        except KeyError:
            close = difflib.get_close_matches(name, list(self.metrics), n=3, cutoff=0.5)
            raise ToolFailure(
                "NotFound",
                f"no metric named {name!r}",
                "Use search_metrics to find the right name.",
                {"did_you_mean": close},
            ) from None


def validate_params(metric: Metric, params: dict[str, Any] | None) -> dict[str, Any]:
    params = dict(params or {})
    unknown = set(params) - set(metric.params)
    if unknown:
        raise ToolFailure(
            "ValidationError",
            f"unknown parameter(s) {sorted(unknown)}",
            f"{metric.name} takes: {sorted(metric.params)}",
        )
    bound: dict[str, Any] = {}
    for pname, spec in metric.params.items():
        v = params.get(pname)
        if v is None:
            if spec.get("required"):
                raise ToolFailure(
                    "ValidationError",
                    f"missing required parameter {pname!r}",
                    spec.get("description", ""),
                )
            bound[pname] = None
            continue
        if spec["type"] == "date" and not (isinstance(v, str) and DATE_RE.match(v)):
            raise ToolFailure("ValidationError", f"{pname} must be a date like 2026-05-31, got {v!r}")
        if spec["type"] == "number" and not isinstance(v, int | float):
            raise ToolFailure("ValidationError", f"{pname} must be a number")
        if spec.get("enum") and v not in spec["enum"]:
            raise ToolFailure("ValidationError", f"{pname} must be one of {spec['enum']}, got {v!r}")
        bound[pname] = v
    return bound


def create_server(home: str | Path | None = None) -> tuple[MCPServer, Runtime]:
    rt = Runtime(home)
    tracer = TraceWriter(rt.paths.traces, rt.version_label)
    mcp = MCPServer("footnote", instructions=INSTRUCTIONS, version="0.2.0")

    def guarded(fn):  # turn expected failures into structured errors
        @functools.wraps(fn)  # keeps the real signature visible, so the SDK builds the right input schema
        def inner(*a: Any, **k: Any) -> dict[str, Any]:
            try:
                return fn(*a, **k)
            except (ToolFailure, GuardError, proposals.ProposalError) as e:
                return _err(e)

        return inner

    def tool(fn):
        writes = fn.__name__ == "propose_metric_update"  # the only tool that writes, and it only writes a proposal file
        ann = ToolAnnotations(read_only_hint=not writes, destructive_hint=False, idempotent_hint=not writes)
        # cleandoc: Python 3.13 strips docstring indentation itself, 3.11/3.12 do not, and agents pay for the whitespace
        desc = inspect.cleandoc(fn.__doc__ or "")
        return mcp.tool(description=desc, annotations=ann)(tracer.traced(fn.__name__)(guarded(fn)))

    @tool
    def search_metrics(query: str, limit: int = 5) -> dict[str, Any]:
        """Find metrics matching a question or keywords. Cheap: returns names and one-line descriptions only.
        Next: get_metric(name) for the best match."""
        if not query.strip():
            raise ToolFailure("ValidationError", "query must not be empty")
        hits = rt.index.search(query, max(1, min(limit, 10)))
        results = [{**rt.metrics[n].brief(), "score": s} for n, s in hits]
        out: dict[str, Any] = {
            "ok": True,
            "results": results,
            "row_count": len(results),
        }
        if not results:
            out["hint"] = "No match. Try different words, or list_metrics to see every metric."
            out["available"] = sorted(rt.metrics)
        return out

    @tool
    def list_metrics() -> dict[str, Any]:
        """List every metric name with its title. Use when search finds nothing."""
        return {
            "ok": True,
            "metrics": [{"name": m.name, "title": m.title} for m in rt.metrics.values()],
        }

    @tool
    def get_metric(name: str) -> dict[str, Any]:
        """Full definition of one metric: parameters, business rules, canonical SQL, version, owner.
        Read the rules before writing any SQL of your own. Also returns trust signals: owner, last verified date,
        how many sealed golden questions exist for it, the columns it reads, and any data-quality checks that
        currently fail on them."""
        m = rt.metric(name)
        cols = rt.metric_columns().get(m.name, [])
        dq = rt.quality_report()
        failing = [r["id"] for r in dq["results"] if r["status"] != "pass" and m.name in r.get("metrics_at_risk", [])]
        n_golden = sum(1 for q in golden.load_golden()["questions"] if q["metric"] == m.name)
        restricted = sorted(c for c in cols if rt.gov.policy.rule(*c.split(".")) is not None)
        trust = {
            "owner": m.owner,
            "last_verified": m.last_verified,
            "golden_questions": n_golden,
            "columns_read": cols,
            "restricted_columns_read": restricted,
            "failing_data_quality_checks": failing,
            "status": "attention" if failing or restricted else "ok",
        }
        return {"ok": True, "metric": m.as_dict(), "trust": trust}

    @tool
    def get_example_sql(metric: str, limit: int = 3) -> dict[str, Any]:
        """Past analyst queries for a metric, most reused first. Shows how the metric is queried in practice.
        Compare them with the canonical SQL: a filter that appears in recent queries but not in the
        definition can mean the definition is stale."""
        m = rt.metric(metric)
        ex = querylog.top_examples(querylog.read_log(rt.paths.query_log), m.name, max(1, min(limit, 10)))
        return {
            "ok": True,
            "metric": m.name,
            "examples": [
                {
                    "id": e["id"],
                    "date": e["ts"],
                    "analyst": e["analyst"],
                    "reuse_count": e["reuse_count"],
                    "sql": e["sql"],
                }
                for e in ex
            ],
            "row_count": len(ex),
        }

    @tool
    def run_metric(name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run a metric's vetted SQL with parameters and return the value. Prefer this over run_query."""
        m = rt.metric(name)
        bound = validate_params(m, params)
        res = run_readonly(rt.need_db(), m.sql, bound, policy=rt.gov.policy)
        value = next(iter(res.rows[0].values())) if res.rows else None
        return {
            "ok": True,
            "metric": m.name,
            "version": m.version,
            "value": value,
            "unit": m.unit,
            "params": {k: v for k, v in bound.items() if v is not None},
            "rules_applied": m.rules,
            "elapsed_ms": res.elapsed_ms,
            "row_count": len(res.rows),
        }

    @tool
    def run_query(sql: str, params: dict[str, Any] | None = None, max_rows: int = 100) -> dict[str, Any]:
        """Run one read-only SELECT against the warehouse (SQLite dialect). Writes are refused.
        Use list_tables and describe_table for exact names. Results are capped by max_rows (up to 1000).
        Restricted columns fail the query (PolicyViolation); masked columns come back NULL with a warning."""
        res = run_readonly(rt.need_db(), sql, params, max_rows=max_rows, policy=rt.gov.policy)
        out: dict[str, Any] = {
            "ok": True,
            "columns": res.columns,
            "rows": res.rows,
            "row_count": len(res.rows),
            "truncated": res.truncated,
            "elapsed_ms": res.elapsed_ms,
        }
        if res.masked_columns:
            out["masked_columns"] = res.masked_columns
            out["warning"] = "These columns are masked by policy and read as NULL; do not draw conclusions from them."
        return out

    def _ro() -> sqlite3.Connection:
        return sqlite3.connect(f"file:{rt.need_db().as_posix()}?mode=ro", uri=True)

    @tool
    def list_tables() -> dict[str, Any]:
        """Table names with row counts."""
        conn = _ro()
        try:
            names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            tables = [
                {
                    "table": n,
                    "rows": conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0],
                }
                for n in names
            ]
        finally:
            conn.close()
        return {"ok": True, "tables": tables, "row_count": len(tables)}

    @tool
    def describe_table(table: str) -> dict[str, Any]:
        """Columns, types and three sample rows for one table."""
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            raise ToolFailure("ValidationError", "table must be a plain identifier")
        conn = _ro()
        try:
            cols = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            if not cols:
                names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                raise ToolFailure(
                    "NotFound",
                    f"no table {table!r}",
                    "Call list_tables.",
                    {"did_you_mean": difflib.get_close_matches(table, names, n=3, cutoff=0.4)},
                )
            conn.row_factory = sqlite3.Row
            sample = [dict(r) for r in conn.execute(f'SELECT * FROM "{table}" LIMIT 3')]
        finally:
            conn.close()
        cols_out = []
        for c in cols:
            entry: dict[str, Any] = {"name": c[1], "type": c[2]}
            rule = rt.gov.policy.rule(table, c[1])
            if rule:
                entry.update(
                    {
                        "classification": rule.classification,
                        "policy": rule.policy,
                        "reason": rule.reason,
                    }
                )
                for row in sample:  # never show a governed value, even as a sample
                    row[c[1]] = None if rule.policy == "mask" else "<restricted>"
            cols_out.append(entry)
        return {"ok": True, "table": table, "columns": cols_out, "sample_rows": sample}

    @tool
    def get_lineage(metric: str) -> dict[str, Any]:
        """Which tables and columns a metric reads, taken from the database engine's own query compiler (not a text parser).
        Includes columns used only in filters and joins. Use it before changing a table or when a number looks wrong."""
        m = rt.metric(metric)
        conn = sqlite3.connect(f"file:{rt.need_db().as_posix()}?mode=ro", uri=True)
        try:
            out = lineage.metric_lineage(conn, m)
        finally:
            conn.close()
        return {"ok": True, **out, "owner": m.owner}

    @tool
    def impact_of_change(table: str, column: str, change: str = "null_out") -> dict[str, Any]:
        """What breaks if a column goes bad? Applies a hypothetical incident to a throwaway in-memory copy of the
        warehouse (null_out, drop_column or rename_column) and re-runs every sealed golden question. Nothing real changes.
        Reports which metrics change or error, with an example, and which are unaffected."""
        try:
            sim = lineage.simulate_change(rt.need_db(), rt.metrics, table, column, change)
        except LookupError as e:
            raise ToolFailure("NotFound", str(e), "Call describe_table for exact column names.") from None
        except ValueError as e:
            raise ToolFailure("ValidationError", str(e)) from None
        readers = lineage.readers_of(table, column, rt.metric_columns())
        sim["metrics_that_read_it"] = readers
        sim["owners"] = {n: rt.metrics[n].owner for n in sim["metrics_affected"]}
        sim["lineage_covers_every_affected_metric"] = set(sim["metrics_affected"]) <= set(readers)
        return {"ok": True, **sim}

    @tool
    def check_data_quality(table: str | None = None) -> dict[str, Any]:
        """Run the declared data-quality checks (unique, not null, accepted values, ranges, foreign keys, custom rules),
        read-only. Failing checks list the metrics they put at risk."""
        res = quality.run_checks(rt.need_db(), rt.gov, table, metric_columns=rt.metric_columns())  # explicit ask: always fresh
        if table and res["checked"] == 0:
            raise ToolFailure(
                "NotFound",
                f"no data-quality checks are declared for table {table!r}",
                "Call check_data_quality() with no table.",
            )
        return {"ok": True, **res}

    @tool
    def check_metric_freshness(name: str, window_days: int = 90) -> dict[str, Any]:
        """Compare a metric's catalog SQL with how analysts recently query it. Reports filters that recent
        queries share but the definition lacks, with the effect on the answer. Evidence only: nothing changes."""
        m = rt.metric(name)
        a = freshness.analyse(
            m.name,
            m.sql,
            querylog.read_log(rt.paths.query_log),
            window_days=max(7, window_days),
        )
        out: dict[str, Any] = {"ok": True, "metric": m.name, "version": m.version, **a}
        cands = a["candidates_missing_from_catalog"]
        out["status"] = "possibly_stale" if cands else "no_drift_detected"
        if cands:
            preds = [c["predicate"] for c in cands]
            suggested = freshness.inject_predicates(m.sql, preds)
            out["suggested_sql"] = suggested
            if suggested:
                try:
                    out["impact"] = proposals.impact(rt.need_db(), m, suggested)
                    out["impact"]["rows"] = out["impact"]["rows"][:5]
                except ToolFailure:
                    pass
            out["next_step"] = "If the owner confirms the rule changed, call propose_metric_update with suggested_sql."
        return out

    @tool
    def propose_metric_update(name: str, new_sql: str, reason: str) -> dict[str, Any]:
        """Propose a new definition. It is stored as PENDING; a person must approve it with the CLI
        (`footnote approve`). You cannot approve or apply it. Include why the rule changed."""
        m = rt.metric(name)
        ev = freshness.analyse(m.name, m.sql, querylog.read_log(rt.paths.query_log))
        p = proposals.create_proposal(rt.paths.proposals, rt.need_db(), m, new_sql, reason, evidence=ev)
        return {
            "ok": True,
            "proposal_id": p["id"],
            "status": p["status"],
            "base_version": p["base_version"],
            "next_step": f"Ask {m.owner} to review. They run: footnote approve {p['id']} --by <name>",
        }

    @tool
    def list_proposals(status: str | None = None) -> dict[str, Any]:
        """Proposed definition changes and their status (pending, approved, rejected)."""
        items = proposals.list_proposals(rt.paths.proposals, status)
        return {
            "ok": True,
            "proposals": [
                {
                    k: p[k]
                    for k in (
                        "id",
                        "metric",
                        "status",
                        "reason",
                        "created_at",
                        "decided_by",
                    )
                }
                for p in items
            ],
            "row_count": len(items),
        }

    @mcp.resource(
        "metric://catalog",
        name="metric-catalog",
        description="Names and titles of every metric.",
        mime_type="application/json",
    )
    def catalog_resource() -> str:
        import json

        return json.dumps([{"name": m.name, "title": m.title, "version": m.version} for m in rt.metrics.values()])

    @mcp.prompt(
        name="answer-a-metric-question",
        description="Answer a business question with the metric ladder.",
    )
    def answer_prompt(question: str) -> str:
        return (
            f"Answer this question using the footnote tools: {question}\n\n"
            "Search for the metric, read its rules, run it with run_metric, and state the metric name, "
            "version, parameters and any rule that affects interpretation. If no metric fits, say so "
            "before writing your own SQL."
        )

    return mcp, rt
