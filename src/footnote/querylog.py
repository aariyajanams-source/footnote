"""Past analyst SQL, the highest-value context for an analytics agent.

The packaged log is synthetic: it is generated from the catalog SQL by `build_synthetic_log`, with
realistic reformatting and, deliberately, a business-rule change part-way through the history (see
README, "Staleness scenario"). A real deployment would load its warehouse query history instead.
"""

from __future__ import annotations

import json
import random
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .catalog import Metric

DRIFT_DATE = date(2026, 4, 1)
DRIFT_PREDICATE = "a.segment <> 'Partner'"
DRIFT_METRICS = {"mrr": "a.is_test = 0", "active_accounts_30d": "a.is_test = 0"}


def _reformat(sql: str, rng: random.Random) -> str:
    sql = sql.strip()
    style = rng.choice(["asis", "compact", "upper"])
    if style == "compact":
        sql = re.sub(r"\s+", " ", sql)
    elif style == "upper":
        sql = sql.replace(" select ", " SELECT ")
    return sql


def build_synthetic_log(metrics: dict[str, Metric], seed: int = 7, entries_per_metric: int = 16) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    analysts = ["a.rao", "m.cho", "d.okafor", "s.iyer", "l.fischer"]
    log: list[dict[str, Any]] = []
    n = 0
    for m in metrics.values():
        for _ in range(entries_per_metric):
            n += 1
            day = date(2026, 1, 5) + timedelta(days=rng.randint(0, 175))
            sql = m.sql.strip()
            drifted = day >= DRIFT_DATE and m.name in DRIFT_METRICS
            if drifted:
                anchor = DRIFT_METRICS[m.name]
                sql = sql.replace(anchor, f"{anchor}\n        AND {DRIFT_PREDICATE}", 1)
            log.append(
                {
                    "id": f"q{n:04d}",
                    "ts": day.isoformat(),
                    "analyst": rng.choice(analysts),
                    "metric": m.name,
                    "reuse_count": max(1, int(rng.expovariate(1 / 6))),
                    "sql": _reformat(sql, rng),
                }
            )
    log.sort(key=lambda e: (e["ts"], e["id"]))
    return log


def write_log(path: Path, entries: list[dict[str, Any]]) -> None:
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")


def read_log(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def top_examples(entries: list[dict[str, Any]], metric: str, limit: int = 3, since: str | None = None) -> list[dict[str, Any]]:
    """Most-reused past queries for a metric; ties broken by recency. since filters by ISO date."""
    pool = [e for e in entries if e["metric"] == metric and (since is None or e["ts"] >= since)]
    pool.sort(key=lambda e: (e["reuse_count"], e["ts"]), reverse=True)
    return pool[:limit]
