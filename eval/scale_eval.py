"""Does the ladder still pay off, and does search still find the right metric, when the catalog is large?

Run: python eval/scale_eval.py   (writes docs/scale-output.txt)

The 8 real metrics are kept and padded with generated distractor metrics, then the 40 golden questions are asked again.
Two kinds of distractor, both written by the author's generator below (so these are not real catalogs):
  near-miss  variants of the real metrics that share their key words (expansion MRR, win rate for renewals, P2 resolution)
  unrelated  combinations from other business areas (marketing, HR, finance, product)
Distractor SQL is never executed; it only counts toward the "dump everything" context size.
"""

from __future__ import annotations

import random
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

from footnote import catalog, seed
from footnote.catalog import Metric, MetricIndex
from footnote.golden import approx_tokens, ddl_text, load_golden

NEAR_MISS = [
    ("expansion_mrr", "Expansion MRR", "Monthly recurring revenue added by upgrades on existing accounts.", ["upsell mrr"]),
    ("contraction_mrr", "Contraction MRR", "Monthly recurring revenue lost to downgrades, not cancellations.", ["downgrade mrr"]),
    (
        "gross_mrr_incl_test",
        "Gross MRR including test accounts",
        "Raw sum of subscription MRR with no exclusions. For reconciliation only.",
        ["raw mrr"],
    ),
    ("mrr_by_region", "MRR by region", "Recurring revenue split by billing region.", ["regional mrr"]),
    ("arr", "Annual recurring revenue", "Twelve times the recurring revenue at a date.", ["arr", "annual run rate"]),
    ("renewal_bookings", "Renewal bookings", "Total amount of won renewal deals in a period.", ["renewals booked"]),
    ("pipeline_created", "Pipeline created", "Amount of new open deals created in a period.", ["new pipeline"]),
    ("renewal_win_rate", "Renewal win rate", "Share of closed renewal deals that were won.", ["renewal close rate"]),
    ("win_rate_by_rep", "Win rate by sales rep", "Share of closed deals won, per account executive.", ["rep win rate"]),
    ("avg_deal_size", "Average deal size", "Mean amount of won new-logo deals in a period.", ["average contract value", "acv"]),
    (
        "sales_cycle_median_days",
        "Median sales cycle",
        "Median days from deal creation to close for won deals.",
        ["median days to close"],
    ),
    (
        "active_accounts_7d",
        "Active accounts (7 days)",
        "Accounts with product usage in the last 7 days.",
        ["weekly active accounts"],
    ),
    (
        "active_users_30d",
        "Active users (30 days)",
        "Distinct users with any query in the last 30 days.",
        ["monthly active users", "mau"],
    ),
    (
        "logo_churn_rate",
        "Logo churn rate",
        "Share of accounts at period start that cancelled during the period.",
        ["customer churn rate"],
    ),
    (
        "net_revenue_retention",
        "Net revenue retention",
        "Recurring revenue from a cohort a year later, including expansion and churn.",
        ["nrr", "net dollar retention"],
    ),
    ("gross_revenue_retention", "Gross revenue retention", "Recurring revenue kept from a cohort, excluding expansion.", ["grr"]),
    (
        "p2_resolution_hours",
        "P2 resolution time",
        "Median hours to resolve priority-2 support tickets.",
        ["p2 ticket resolution"],
    ),
    ("first_response_minutes", "First response time", "Median minutes to first reply on support tickets.", ["frt"]),
    ("ticket_backlog", "Open ticket backlog", "Number of unresolved support tickets at a date.", ["support backlog"]),
    ("event_registrations_count", "Event registrations", "Registrations for events in a period.", ["event signups"]),
    ("event_attendance_rate", "Event attendance rate", "Share of registrants who attended.", ["show rate"]),
    (
        "event_sourced_pipeline",
        "Event-sourced pipeline",
        "Pipeline from deals whose first touch was an event.",
        ["event sourced deals"],
    ),
    ("usage_queries_per_account", "Queries per account", "Mean daily queries per active account.", ["usage intensity"]),
    ("trial_conversion_rate", "Trial conversion rate", "Share of trials that became paid subscriptions.", ["trial to paid"]),
]
AREAS = {
    "marketing": (
        ["ad spend", "cost per lead", "click-through rate", "website sessions", "email open rate", "webinar signups", "MQLs"],
        "marketing-ops",
    ),
    "people": (
        ["headcount", "attrition", "time to hire", "offer acceptance rate", "engagement score", "training hours"],
        "people-analytics",
    ),
    "finance": (
        ["gross margin", "cash balance", "days sales outstanding", "operating expense", "burn multiple", "invoice count"],
        "finance-analytics",
    ),
    "product": (
        ["feature adoption", "page load time", "crash rate", "onboarding completion", "API error rate", "dashboard views"],
        "product-analytics",
    ),
    "ops": (
        ["warehouse cost", "pipeline job failures", "data freshness lag", "query cost", "storage used", "incident count"],
        "data-platform",
    ),
}
CUTS = ["", " by country", " by plan", " by channel", " for EMEA", " for APAC", " weekly", " quarterly", " by team", " by cohort"]


def make(name: str, title: str, desc: str, aliases: list[str], owner: str, rng: random.Random, template: Metric) -> Metric:
    return Metric(
        name=name,
        title=title,
        description=desc,
        owner=owner,
        version=1,
        sql=template.sql.replace("value", f"value_{rng.randint(1, 9)}", 1),
        params=dict(template.params),
        rules=[f"Exclude test accounts (accounts.is_test = 1) from {title.lower()}.", "Use UTC dates."],
        tables=list(template.tables),
        aliases=aliases,
        tags=[name.split("_")[0]],
        unit=template.unit,
        last_verified="2026-06-30",
    )


def catalog_of(size: int, real: dict[str, Metric], seed_: int = 1) -> dict[str, Metric]:
    rng = random.Random(seed_)
    out = dict(real)
    templates = list(real.values())
    if size > len(out):
        for name, title, desc, aliases in NEAR_MISS[: size - len(out)]:
            out[name] = make(name, title, desc, aliases, "analytics", rng, rng.choice(templates))
    combos = [(a, m, c) for a, (ms, _) in AREAS.items() for m in ms for c in CUTS]
    rng.shuffle(combos)
    i = 0
    while len(out) < size:
        area, measure, cut = combos[i % len(combos)]
        suffix = f" v{i // len(combos) + 2}" if i >= len(combos) else ""
        title = (measure + cut + suffix).strip()
        name = title.lower().replace(" ", "_").replace("-", "_")
        out[name] = make(
            name,
            title.capitalize(),
            f"{measure.capitalize()}{cut} for the {area} team.",
            [],
            AREAS[area][1],
            rng,
            rng.choice(templates),
        )
        i += 1
    return out


HEADER = "catalog  near-miss  top-1        top-3        dump-everything  ladder (mean)  ratio  index build  search p50 / p95"
HELDOUT = Path(__file__).resolve().parent / "heldout_questions.yaml"


def main() -> int:
    import yaml

    real = catalog.load_catalog()
    sets = {"golden": load_golden()["questions"], "held-out": yaml.safe_load(HELDOUT.read_text(encoding="utf-8"))}
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "w.db"
        seed.build(db)
        conn = sqlite3.connect(db)
        schema = ddl_text(conn)
        conn.close()

    lines = []
    for set_name, golden in sets.items():
        lines += [
            f"== {set_name} questions ({len(golden)})",
            HEADER,
        ]
        lines += run_set(golden, real, schema)
        lines.append("")
    lines += [
        "tokens are a characters/4 estimate; ladder = top-3 search briefs + the chosen definition",
        "(the example-SQL step is left out here).",
        "the same questions are asked at every size; distractors come from this script's generator, not a real catalog.",
    ]
    text = "\n".join(lines) + "\n"
    print(text)
    (Path(__file__).resolve().parent.parent / "docs" / "scale-output.txt").write_text(text, encoding="utf-8")
    return 0


def run_set(golden, real, schema) -> list[str]:
    lines = []
    for size in (8, 32, 100, 300, 1000, 3000):
        cat = catalog_of(size, real)
        near = sum(1 for n in cat if n in {x[0] for x in NEAR_MISS})
        t0 = time.perf_counter()
        idx = MetricIndex(cat)
        build_ms = (time.perf_counter() - t0) * 1000
        top1 = top3 = 0
        ladder, lat = [], []
        for q in golden:
            t0 = time.perf_counter()
            hits = [n for n, _ in idx.search(q["question"], limit=3)]
            lat.append((time.perf_counter() - t0) * 1000)
            top1 += bool(hits) and hits[0] == q["metric"]
            top3 += q["metric"] in hits
            ladder.append(approx_tokens(" ".join(str(cat[n].brief()) for n in hits) + str(cat[q["metric"]].as_dict())))
        dump = approx_tokens(
            schema + "\n" + "\n".join(f"{m.name}: {m.description} Rules: {' '.join(m.rules)} SQL: {m.sql}" for m in cat.values())
        )
        mean_ladder = statistics.mean(ladder)
        lat.sort()
        p50, p95 = lat[len(lat) // 2], lat[int(len(lat) * 0.95) - 1]
        n = len(golden)
        lines.append(
            f"{size:>7}  {near:>9}  {top1:>2}/{n} {top1 / n:4.0%}  {top3:>2}/{n} {top3 / n:4.0%}  "
            f"{dump:>15,}  {mean_ladder:>13,.0f}  {dump / mean_ladder:>5.0f}x  {build_ms:>8.1f} ms  {p50:6.2f} / {p95:.2f} ms"
        )
    return lines


if __name__ == "__main__":
    sys.exit(main())
