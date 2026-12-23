"""Golden questions with sealed answers, and the benchmark that uses them.

What the benchmark measures (and does not):
  * It has NO language model in the loop. It measures whether the context this server supplies is
    correct and cheap: does the right metric come up, does its canonical SQL reproduce the sealed
    answer, and how many tokens does the progressive ladder cost compared with dumping everything.
  * The naive column shows what schema-only SQL gets wrong. The naive SQL was written by hand by the
    author, so it illustrates the cost of undocumented rules; it is not a measured model score.
"""

from __future__ import annotations

import copy
import functools
import math
import sqlite3
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from .catalog import Metric, MetricIndex
from .traces import approx_tokens

FLOAT_ABS_TOL = 0.01
FLOAT_REL_TOL = 1e-6


@functools.lru_cache(maxsize=1)
def _golden_cached() -> dict[str, Any]:
    text = resources.files("footnote").joinpath("data/golden.yaml").read_text(encoding="utf-8")
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)  # the C parser when libyaml is present; same result
    return yaml.load(text, Loader=loader)  # noqa: S506 - a safe loader in both cases


def load_golden() -> dict[str, Any]:
    """The packaged golden set. Parsed once per process (it ships inside the package and does not change);
    callers get their own copy, so mutating it cannot leak between calls."""
    return copy.deepcopy(_golden_cached())


def bind(metric: Metric, params: dict[str, Any]) -> dict[str, Any]:
    return {k: params.get(k) for k in metric.params}


def grade(value: Any, expected: Any) -> bool:
    """Integers must match exactly; floats within a small tolerance; NULL matches NULL."""
    if value is None or expected is None:
        return value is None and expected is None
    if isinstance(expected, int) and isinstance(value, int):
        return value == expected
    return math.isclose(float(value), float(expected), rel_tol=FLOAT_REL_TOL, abs_tol=FLOAT_ABS_TOL)


def _scalar(conn: sqlite3.Connection, sql: str, params: dict[str, Any]) -> Any:
    row = conn.execute(sql, params).fetchone()
    return None if row is None else row[0]


def ddl_text(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND sql IS NOT NULL ORDER BY name").fetchall()
    return "\n".join(r[0] for r in rows)


def run_benchmark(db_path: str | Path, metrics: dict[str, Metric], examples_for: Any = None) -> dict[str, Any]:
    golden = load_golden()
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    index = MetricIndex(metrics)
    schema = ddl_text(conn)
    all_defs = "\n".join(f"{m.name}: {m.description} Rules: {' '.join(m.rules)} SQL: {m.sql}" for m in metrics.values())
    naive_context_tokens = approx_tokens(schema + "\n" + all_defs)

    rows, top1, top3, canon_ok, naive_ok, ladder_tokens = [], 0, 0, 0, 0, []
    per_metric: dict[str, dict[str, int]] = {}
    for q in golden["questions"]:
        m = metrics[q["metric"]]
        params = bind(m, q["params"])
        hits = [n for n, _ in index.search(q["question"], limit=3)]
        is1, is3 = bool(hits) and hits[0] == m.name, m.name in hits
        top1 += is1
        top3 += is3
        canon = _scalar(conn, m.sql, params)
        naive = _scalar(conn, golden["naive_sql"][m.name], params)
        c_ok, n_ok = grade(canon, q["answer"]), grade(naive, q["answer"])
        canon_ok += c_ok
        naive_ok += n_ok
        pm = per_metric.setdefault(m.name, {"n": 0, "canonical": 0, "naive": 0})
        pm["n"] += 1
        pm["canonical"] += c_ok
        pm["naive"] += n_ok
        # tokens the agent would read on the ladder: search result brief + the chosen metric + one example
        brief = " ".join(str(metrics[n].brief()) for n in hits)
        chosen = str(m.as_dict())
        ex = examples_for(m.name) if examples_for else ""
        ladder_tokens.append(approx_tokens(brief + chosen + ex))
        rows.append(
            {
                "id": q["id"],
                "metric": m.name,
                "top1": is1,
                "canonical_correct": c_ok,
                "naive_correct": n_ok,
            }
        )
    conn.close()
    n = len(golden["questions"])
    mean_ladder = sum(ladder_tokens) / n
    return {
        "questions": n,
        "retrieval_top1": top1 / n,
        "retrieval_top3": top3 / n,
        "canonical_sql_correct": canon_ok / n,
        "naive_sql_correct": naive_ok / n,
        "context_tokens_dump_everything_est": naive_context_tokens,
        "context_tokens_ladder_mean_est": round(mean_ladder),
        "token_reduction_factor_est": round(naive_context_tokens / mean_ladder, 1),
        "per_metric": per_metric,
        "rows": rows,
    }
