"""Builds src/footnote/data/golden.yaml: 40 questions with sealed answers.

Sealed answers come from the REFERENCE SQL below, which is formulated independently of the catalog
SQL (subqueries and anti-joins instead of the catalog's joins and window functions). The NAIVE SQL
is what a schema-only reader would plausibly write; it exists to show what undocumented business
rules cost. Both are written by hand by the author, so the benchmark is a constructed illustration,
not a measurement of any language model.

Usage: python eval/build_golden.py   (rewrites the yaml; run after changing the seed or the SQL)
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from footnote import seed  # noqa: E402

TEST = "NOT IN (SELECT account_id FROM accounts WHERE is_test = 1)"
SEG = "(:segment IS NULL OR {col} IN (SELECT account_id FROM accounts WHERE segment = :segment))"

REFERENCE = {
    "mrr": f"""
SELECT ROUND(COALESCE(SUM(mrr), 0), 2) AS value FROM subscriptions
WHERE account_id {TEST}
  AND date(started_at) <= date(:as_of)
  AND COALESCE(date(ended_at), '9999-12-31') > date(:as_of)
  AND {SEG.format(col="account_id")}
""",
    "new_logo_bookings": f"""
SELECT ROUND(COALESCE(SUM(d.amount), 0), 2) AS value FROM deals d
WHERE d.stage = 'won' AND d.is_renewal = 0
  AND d.deal_id = (SELECT d2.deal_id FROM deals d2 WHERE d2.account_id = d.account_id
                   AND d2.stage = 'won' AND d2.is_renewal = 0 ORDER BY d2.closed_at, d2.deal_id LIMIT 1)
  AND d.closed_at >= :start AND d.closed_at <= :end
  AND d.account_id {TEST}
  AND {SEG.format(col="d.account_id")}
""",
    "win_rate": f"""
WITH base AS (
  SELECT d.stage FROM deals d
  WHERE d.stage IN ('won', 'lost') AND d.is_renewal = 0
    AND d.closed_at >= :start AND d.closed_at <= :end
    AND d.account_id {TEST}
    AND {SEG.format(col="d.account_id")}
)
SELECT ROUND(CAST((SELECT COUNT(*) FROM base WHERE stage = 'won') AS REAL)
             / NULLIF((SELECT COUNT(*) FROM base), 0), 4) AS value
""",
    "avg_sales_cycle_days": f"""
SELECT ROUND(AVG(CAST(julianday(closed_at) - julianday(created_at) AS REAL)), 2) AS value FROM deals
WHERE stage = 'won' AND is_renewal = 0 AND closed_at >= :start AND closed_at <= :end
  AND account_id {TEST}
  AND {SEG.format(col="account_id")}
""",
    "active_accounts_30d": """
SELECT COUNT(*) AS value FROM accounts a
WHERE a.is_test = 0 AND (:segment IS NULL OR a.segment = :segment)
  AND a.account_id IN (SELECT account_id FROM usage_daily
                       WHERE queries > 0 AND day >= date(:as_of, '-29 day') AND day <= :as_of)
  AND a.account_id IN (SELECT account_id FROM subscriptions
                       WHERE started_at <= :as_of AND (ended_at IS NULL OR ended_at > :as_of))
""",
    "churned_mrr": f"""
SELECT ROUND(COALESCE(SUM(s.mrr), 0), 2) AS value FROM subscriptions s
LEFT JOIN subscriptions r ON r.account_id = s.account_id AND r.sub_id <> s.sub_id
  AND r.started_at <= :end AND (r.ended_at IS NULL OR r.ended_at > :end)
WHERE r.sub_id IS NULL AND s.ended_at >= :start AND s.ended_at <= :end
  AND s.account_id {TEST}
  AND {SEG.format(col="s.account_id")}
""",
    "p1_resolution_hours": f"""
SELECT ROUND(AVG((strftime('%s', resolved_at) - strftime('%s', opened_at)) / 3600.0), 2) AS value
FROM support_tickets
WHERE priority = 'P1' AND resolved_at IS NOT NULL
  AND date(opened_at) >= :start AND date(opened_at) <= :end
  AND account_id {TEST}
""",
    "event_influenced_pipeline": f"""
SELECT ROUND(COALESCE(SUM(d.amount), 0), 2) AS value FROM deals d, events e
WHERE e.name = :event AND d.is_renewal = 0
  AND d.created_at > e.event_date AND julianday(d.created_at) - julianday(e.event_date) <= 90
  AND d.account_id {TEST}
  AND d.account_id IN (SELECT c.account_id FROM contacts c WHERE c.contact_id IN
        (SELECT contact_id FROM event_registrations WHERE event_id = e.event_id AND status = 'attended'))
""",
}

NAIVE = {
    "mrr": """
SELECT ROUND(SUM(s.mrr), 2) AS value FROM subscriptions s JOIN accounts a ON a.account_id = s.account_id
WHERE s.ended_at IS NULL AND (:segment IS NULL OR a.segment = :segment)
""",
    "new_logo_bookings": """
SELECT ROUND(SUM(d.amount), 2) AS value FROM deals d JOIN accounts a ON a.account_id = d.account_id
WHERE d.stage = 'won' AND d.closed_at BETWEEN :start AND :end AND (:segment IS NULL OR a.segment = :segment)
""",
    "win_rate": """
SELECT ROUND(1.0 * SUM(d.stage = 'won') / COUNT(*), 4) AS value FROM deals d JOIN accounts a ON a.account_id = d.account_id
WHERE d.stage IN ('won', 'lost') AND d.closed_at BETWEEN :start AND :end AND (:segment IS NULL OR a.segment = :segment)
""",
    "avg_sales_cycle_days": """
SELECT ROUND(AVG(julianday(d.closed_at) - julianday(d.created_at)), 2) AS value FROM deals d
JOIN accounts a ON a.account_id = d.account_id
WHERE d.stage = 'won' AND d.closed_at BETWEEN :start AND :end AND (:segment IS NULL OR a.segment = :segment)
""",
    "active_accounts_30d": """
SELECT COUNT(DISTINCT u.account_id) AS value FROM usage_daily u JOIN accounts a ON a.account_id = u.account_id
WHERE u.day BETWEEN date(:as_of, '-30 days') AND :as_of AND (:segment IS NULL OR a.segment = :segment)
""",
    "churned_mrr": """
SELECT ROUND(SUM(s.mrr), 2) AS value FROM subscriptions s JOIN accounts a ON a.account_id = s.account_id
WHERE s.ended_at BETWEEN :start AND :end AND (:segment IS NULL OR a.segment = :segment)
""",
    "p1_resolution_hours": """
SELECT ROUND(AVG((julianday(resolved_at) - julianday(opened_at)) * 24), 2) AS value FROM support_tickets
WHERE priority = 'P1' AND opened_at BETWEEN :start AND :end
""",
    "event_influenced_pipeline": """
SELECT ROUND(SUM(d.amount), 2) AS value FROM events e
JOIN event_registrations r ON r.event_id = e.event_id
JOIN contacts c ON c.contact_id = r.contact_id
JOIN deals d ON d.account_id = c.account_id
WHERE e.name = :event
""",
}

SEGS = [None, "Enterprise", "SMB", "Mid-Market", None]
RANGES = [
    ("2025-07-01", "2025-09-30"),
    ("2025-10-01", "2025-12-31"),
    ("2026-01-01", "2026-03-31"),
    ("2026-04-01", "2026-06-30"),
    ("2025-09-01", "2026-02-28"),
]
AS_OF = ["2026-04-15", "2026-05-01", "2026-05-31", "2026-06-15", "2026-06-30"]
MRR_AS_OF = ["2025-06-30", "2025-12-31", "2026-03-31", "2026-05-31", "2026-06-30"]
EVENTS = [
    "Data Summit 2025",
    "Context Conf 2025",
    "Data Summit Fall 2025",
    "Analytics Leaders Roadshow",
    "Context Conf 2026",
]
RESOLVED_RANGES = [
    ("2025-03-01", "2025-05-31"),
    ("2025-06-01", "2025-08-31"),
    ("2025-09-01", "2025-11-30"),
    ("2025-12-01", "2026-02-28"),
    ("2026-03-01", "2026-06-30"),
]


def seg_txt(seg: str | None) -> str:
    return f" for {seg} accounts" if seg else ""


def questions() -> list[dict]:
    out: list[dict] = []
    n = 0

    def add(metric: str, question: str, params: dict) -> None:
        nonlocal n
        n += 1
        out.append(
            {
                "id": f"g{n:02d}",
                "metric": metric,
                "question": question,
                "params": params,
            }
        )

    for i in range(5):
        seg = SEGS[i]
        a = MRR_AS_OF[i]
        add(
            "mrr",
            f"What was our MRR on {a}{seg_txt(seg)}?"
            if i % 2 == 0
            else f"How much recurring revenue did we have live as of {a}{seg_txt(seg)}?",
            {"as_of": a, "segment": seg},
        )
    for i in range(5):
        s, e = RANGES[i]
        seg = SEGS[(i + 1) % 5]
        add(
            "new_logo_bookings",
            f"How much new logo bookings did we close between {s} and {e}{seg_txt(seg)}?"
            if i % 2 == 0
            else f"What did first-time customers sign for from {s} to {e}{seg_txt(seg)}?",
            {"start": s, "end": e, "segment": seg},
        )
    for i in range(5):
        s, e = RANGES[(i + 1) % 5]
        seg = SEGS[(i + 2) % 5]
        add(
            "win_rate",
            f"What was the win rate from {s} to {e}{seg_txt(seg)}?"
            if i % 2 == 0
            else f"What share of closed deals did we win between {s} and {e}{seg_txt(seg)}?",
            {"start": s, "end": e, "segment": seg},
        )
    for i in range(5):
        s, e = RANGES[(i + 2) % 5]
        seg = SEGS[(i + 3) % 5]
        add(
            "avg_sales_cycle_days",
            f"What was the average sales cycle in days for deals won from {s} to {e}{seg_txt(seg)}?"
            if i % 2 == 0
            else f"How long does it take to close a deal, on average, for wins between {s} and {e}{seg_txt(seg)}?",
            {"start": s, "end": e, "segment": seg},
        )
    for i in range(5):
        a = AS_OF[i]
        seg = SEGS[(i + 4) % 5]
        add(
            "active_accounts_30d",
            f"How many active accounts did we have in the 30 days to {a}{seg_txt(seg)}?"
            if i % 2 == 0
            else f"How many paying customers were using the product in the month ending {a}{seg_txt(seg)}?",
            {"as_of": a, "segment": seg},
        )
    for i in range(5):
        s, e = RANGES[i]
        seg = SEGS[(i + 2) % 5]
        add(
            "churned_mrr",
            f"How much MRR churned between {s} and {e}{seg_txt(seg)}?"
            if i % 2 == 0
            else f"What recurring revenue did we lose to cancellations from {s} to {e}{seg_txt(seg)}?",
            {"start": s, "end": e, "segment": seg},
        )
    for i in range(5):
        s, e = RESOLVED_RANGES[i]
        add(
            "p1_resolution_hours",
            f"What was the mean P1 ticket resolution time in hours for tickets opened between {s} and {e}?"
            if i % 2 == 0
            else f"How quickly did we resolve critical tickets opened from {s} to {e}?",
            {"start": s, "end": e},
        )
    for i in range(5):
        ev = EVENTS[i]
        add(
            "event_influenced_pipeline",
            f"How much pipeline did {ev} influence?" if i % 2 == 0 else f"What is the pipeline value from attendees of {ev}?",
            {"event": ev},
        )
    return out


def bind(metric: str, params: dict) -> dict:
    """Optional parameters are explicitly NULL so every named parameter in the SQL is bound."""
    keys = {
        "mrr": ["as_of", "segment"],
        "new_logo_bookings": ["start", "end", "segment"],
        "win_rate": ["start", "end", "segment"],
        "avg_sales_cycle_days": ["start", "end", "segment"],
        "active_accounts_30d": ["as_of", "segment"],
        "churned_mrr": ["start", "end", "segment"],
        "p1_resolution_hours": ["start", "end"],
        "event_influenced_pipeline": ["event"],
    }[metric]
    return {k: params.get(k) for k in keys}


def main() -> None:
    qs = questions()
    with tempfile.TemporaryDirectory() as tmp:
        db = seed.build(Path(tmp) / "w.db")
        conn = sqlite3.connect(db)
        for q in qs:
            row = conn.execute(REFERENCE[q["metric"]], bind(q["metric"], q["params"])).fetchone()
            q["answer"] = row[0]
        conn.close()
    doc = {
        "seed": seed.SEED,
        "reference_sql": {k: v.strip() for k, v in REFERENCE.items()},
        "naive_sql": {k: v.strip() for k, v in NAIVE.items()},
        "questions": qs,
    }

    class Dumper(yaml.SafeDumper):
        pass

    def str_presenter(dumper, data):
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|" if "\n" in data else None)

    Dumper.add_representer(str, str_presenter)
    out = Path(__file__).resolve().parents[1] / "src/footnote/data/golden.yaml"
    out.write_text(
        "# Generated by eval/build_golden.py. Do not edit by hand.\n"
        + yaml.dump(doc, Dumper=Dumper, sort_keys=False, width=110, allow_unicode=True),
        encoding="utf-8",
    )
    nulls = [q["id"] for q in qs if q["answer"] in (None, 0, 0.0)]
    print(f"wrote {out} with {len(qs)} questions; null-or-zero answers: {nulls}")


if __name__ == "__main__":
    main()
