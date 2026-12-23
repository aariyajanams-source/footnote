"""Metric catalog: loading, validation, versioned overlays and BM25 search."""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

PARAM_RE = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REQUIRED_KEYS = (
    "name",
    "title",
    "description",
    "owner",
    "version",
    "params",
    "rules",
    "tables",
    "sql",
)


class CatalogError(ValueError):
    """The catalog file is malformed."""


@dataclass
class Metric:
    name: str
    title: str
    description: str
    owner: str
    version: int
    sql: str
    params: dict[str, dict[str, Any]]
    rules: list[str]
    tables: list[str]
    aliases: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    unit: str = ""
    last_verified: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "owner": self.owner,
            "version": self.version,
            "unit": self.unit,
            "last_verified": self.last_verified,
            "params": self.params,
            "rules": self.rules,
            "tables": self.tables,
            "sql": self.sql.strip(),
            "history": self.history,
        }

    def brief(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "unit": self.unit,
            "params": sorted(self.params),
            "version": self.version,
        }


def sql_placeholders(sql: str) -> set[str]:
    return set(PARAM_RE.findall(sql))


def validate_metric(raw: dict[str, Any]) -> Metric:
    missing = [k for k in REQUIRED_KEYS if k not in raw]
    if missing:
        raise CatalogError(f"metric {raw.get('name', '?')!r} is missing keys: {', '.join(missing)}")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", raw["name"]):
        raise CatalogError(f"metric name {raw['name']!r} must be snake_case")
    declared = set(raw["params"])
    used = sql_placeholders(raw["sql"])
    if declared != used:
        raise CatalogError(f"metric {raw['name']!r}: params {sorted(declared)} do not match SQL placeholders {sorted(used)}")
    for pname, spec in raw["params"].items():
        if spec.get("type") not in ("date", "string", "number"):
            raise CatalogError(f"metric {raw['name']!r} param {pname!r}: type must be date, string or number")
    if not raw["rules"]:
        raise CatalogError(f"metric {raw['name']!r} must document at least one rule")
    return Metric(
        name=raw["name"],
        title=raw["title"],
        description=raw["description"],
        owner=raw["owner"],
        version=int(raw["version"]),
        sql=raw["sql"],
        params=raw["params"],
        rules=list(raw["rules"]),
        tables=list(raw["tables"]),
        aliases=list(raw.get("aliases", [])),
        tags=list(raw.get("tags", [])),
        unit=raw.get("unit", ""),
        last_verified=str(raw.get("last_verified", "")),
        history=list(raw.get("history", [])),
    )


def packaged_catalog_text() -> str:
    return resources.files("footnote").joinpath("data/metrics.yaml").read_text(encoding="utf-8")


def load_catalog(overlay_path: Path | None = None, text: str | None = None) -> dict[str, Metric]:
    """Load the packaged catalog, then apply approved overlay versions on top."""
    doc = yaml.safe_load(text if text is not None else packaged_catalog_text())
    if not isinstance(doc, dict) or "metrics" not in doc:
        raise CatalogError("catalog must be a mapping with a top-level 'metrics' list")
    out: dict[str, Metric] = {}
    for raw in doc["metrics"]:
        m = validate_metric(raw)
        if m.name in out:
            raise CatalogError(f"duplicate metric name {m.name!r}")
        out[m.name] = m
    if overlay_path and overlay_path.exists():
        overlay = yaml.safe_load(overlay_path.read_text(encoding="utf-8")) or {}
        for name, versions in overlay.items():
            if name not in out:
                continue
            base = out[name]
            for v in sorted(versions, key=lambda x: x["version"]):
                raw = {**base.as_dict(), "aliases": base.aliases, "tags": base.tags}
                raw.update(
                    {
                        "sql": v["sql"],
                        "version": v["version"],
                        "last_verified": v.get("approved_at", "")[:10],
                    }
                )
                raw["history"] = [*base.history, {k: v[k] for k in v if k != "sql"}]
                base = validate_metric(raw)
            out[name] = base
    return out


def check_sql_compiles(conn: sqlite3.Connection, metric: Metric) -> None:
    """EXPLAIN the canonical SQL against a live database to catch typos before serving it."""
    params = {p: None for p in metric.params}
    conn.execute("EXPLAIN " + metric.sql, params)


# ---------------------------------------------------------------- search (BM25)

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset(
    "a an the of in on for to and or is are was were by with from at as it its that this what how many much".split()
)


_SUFFIXES = ("ations", "ation", "ings", "ing", "ed", "es", "s")


def stem(token: str) -> str:
    """Tiny suffix stripper (not Porter): enough to join churn/churned and cancelled/cancellations."""
    if token.isdigit():
        return token
    for suf in _SUFFIXES:
        if token.endswith(suf) and len(token) - len(suf) >= 3 and not token.endswith("ss"):
            return token[: -len(suf)]
    return token


_DATES = re.compile(r"\b\d{4}-\d{2}-\d{2}\b|\b(?:19|20)\d{2}\b")


def tokenize(text: str) -> list[str]:
    return [stem(t) for t in _TOKEN.findall(text.lower()) if t not in _STOP]


class MetricIndex:
    """Small BM25 index over metric names, aliases, tags, descriptions and rules."""

    FIELD_WEIGHTS = (
        ("name", 3),
        ("title", 3),
        ("aliases", 3),
        ("tags", 2),
        ("description", 1),
        ("rules", 1),
    )

    def __init__(self, metrics: dict[str, Metric], k1: float = 1.5, b: float = 0.75) -> None:
        self.k1, self.b = k1, b
        self.docs: dict[str, Counter[str]] = {}
        self.lengths: dict[str, int] = {}
        for m in metrics.values():
            bag: Counter[str] = Counter()
            fields = {
                "name": m.name.replace("_", " "),
                "title": m.title,
                "aliases": " ".join(m.aliases),
                "tags": " ".join(m.tags),
                "description": m.description,
                "rules": " ".join(m.rules),
            }
            length = 0
            for fname, weight in self.FIELD_WEIGHTS:
                for tok in tokenize(fields[fname]):
                    bag[tok] += weight
                    if fname != "rules":
                        length += weight
            self.docs[m.name] = bag
            # Length normalisation ignores the rules prose: a well-documented metric should not rank below a terse one.
            self.lengths[m.name] = max(1, length)
        # Exact phrases (name, title, aliases) that appear contiguously in a query earn a boost.
        self.phrases: dict[str, list[tuple[str, ...]]] = {}
        for m in metrics.values():
            phrases = [m.name.replace("_", " "), m.title, *m.aliases]
            self.phrases[m.name] = [tuple(tokenize(p)) for p in phrases if tokenize(p)]
        self.avgdl = sum(self.lengths.values()) / max(1, len(self.lengths))
        df: Counter[str] = Counter()
        for bag in self.docs.values():
            df.update(bag.keys())
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def search(self, query: str, limit: int = 5) -> list[tuple[str, float]]:
        # Dates and years say nothing about which metric is meant; other numbers can ("30 days", "P1").
        q = [t for t in tokenize(_DATES.sub(" ", query)) if not (t.isdigit() and len(t) == 4)]
        scored = []
        for name, bag in self.docs.items():
            dl = self.lengths[name]
            score = 0.0
            for t in q:
                tf = bag.get(t, 0)
                if not tf:
                    continue
                score += self.idf.get(t, 0.0) * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            for phrase in self.phrases[name]:
                n = len(phrase)
                if any(tuple(q[i : i + n]) == phrase for i in range(len(q) - n + 1)):
                    # scaled by how informative the phrase is, so the boost keeps pace with BM25 as the catalog grows
                    score += 2.0 * sum(self.idf.get(t, 0.0) for t in phrase)
            if score > 0:
                scored.append((name, round(score, 4)))
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored[:limit]
