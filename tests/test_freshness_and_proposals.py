import pytest
import yaml

from footnote import catalog, freshness, proposals, querylog
from footnote.proposals import ProposalError


def test_conjunct_splitting_keeps_between_together():
    sql = "SELECT 1 FROM t WHERE a = 1 AND d BETWEEN :s AND :e AND (x IS NULL OR y = 2) AND z <> 'Partner' GROUP BY 1"
    assert freshness.conjuncts(sql) == [
        "a = 1",
        "d between :s and :e",
        "(x is null or y = 2)",
        "z <> 'partner'",
    ]


def test_conjuncts_ignore_where_inside_ctes_and_subqueries(metrics):
    got = freshness.conjuncts(metrics["new_logo_bookings"].sql)
    assert "r.rn = 1" in got and "d.stage = 'won' and d.is_renewal = 0" not in got


def test_original_case_is_preserved_for_suggestions(metrics):
    log = querylog.build_synthetic_log(metrics)
    res = freshness.analyse("mrr", metrics["mrr"].sql, log)
    pred = res["candidates_missing_from_catalog"][0]["predicate"]
    assert pred == "a.segment <> 'Partner'"  # SQLite compares strings case-sensitively


def test_drift_is_flagged_exactly_where_it_was_planted(metrics):
    log = querylog.build_synthetic_log(metrics)
    flagged = {n for n, m in metrics.items() if freshness.analyse(n, m.sql, log)["candidates_missing_from_catalog"]}
    assert flagged == {"mrr", "active_accounts_30d"}


def test_no_drift_when_the_log_matches_the_catalog(metrics):
    clean = [{**e, "sql": metrics[e["metric"]].sql} for e in querylog.build_synthetic_log(metrics)]
    assert all(not freshness.analyse(n, m.sql, clean)["candidates_missing_from_catalog"] for n, m in metrics.items())


def test_a_single_odd_query_is_not_drift(metrics):
    log = [
        {
            "id": "q1",
            "ts": "2026-06-01",
            "analyst": "x",
            "metric": "mrr",
            "reuse_count": 1,
            "sql": metrics["mrr"].sql.replace("a.is_test = 0", "a.is_test = 0 AND a.region = 'NA'"),
        }
    ]
    assert not freshness.analyse("mrr", metrics["mrr"].sql, log)["candidates_missing_from_catalog"]


def test_inject_predicates_returns_none_without_where():
    assert freshness.inject_predicates("SELECT 1", ["x = 1"]) is None


# ------------------------------------------------------------------ proposals


@pytest.fixture
def ctx(home, metrics):
    m = metrics["mrr"]
    sql = freshness.inject_predicates(m.sql, ["a.segment <> 'Partner'"])
    return home, m, sql


def _create(home, m, sql, reason="Partner accounts are no longer counted in MRR."):
    return proposals.create_proposal(home / "proposals.json", home / "warehouse.db", m, sql, reason)


def test_create_validates_everything(ctx):
    home, m, sql = ctx
    with pytest.raises(ProposalError, match="reason"):
        _create(home, m, sql, reason="x")
    with pytest.raises(ProposalError, match="identical"):
        _create(home, m, m.sql)
    with pytest.raises(ProposalError, match="placeholders"):
        _create(home, m, sql.replace(":as_of", ":when"))
    with pytest.raises(ProposalError, match="compile"):
        _create(home, m, sql.replace("subscriptions s", "subscriptionz s"))


def test_create_is_idempotent_and_starts_pending(ctx):
    home, m, sql = ctx
    a, b = _create(home, m, sql), _create(home, m, sql)
    assert a["id"] == b["id"] and a["status"] == "pending"
    assert len(proposals.list_proposals(home / "proposals.json")) == 1


def test_impact_reports_which_answers_change(ctx):
    home, m, sql = ctx
    rep = proposals.impact(home / "warehouse.db", m, sql)
    assert rep["probes"] == 5 and rep["changed"] == 1 and not rep["errors"]
    changed = next(r for r in rep["rows"] if r["changed"])
    assert changed["proposed"] < changed["current"]


def test_gate_refuses_a_behaviour_change_without_acknowledgement(ctx):
    home, m, sql = ctx
    p = _create(home, m, sql)
    with pytest.raises(ProposalError) as e:
        proposals.approve(
            home / "proposals.json",
            home / "overlay.yaml",
            home / "warehouse.db",
            m,
            p["id"],
            "owner",
        )
    assert e.value.category == "GateFailed" and "--accept-diff" in e.value.message
    assert not (home / "overlay.yaml").exists()
    assert proposals.get_proposal(home / "proposals.json", p["id"])["status"] == "pending"


def test_approval_writes_a_versioned_audited_overlay(ctx):
    home, m, sql = ctx
    p = _create(home, m, sql)
    out = proposals.approve(
        home / "proposals.json",
        home / "overlay.yaml",
        home / "warehouse.db",
        m,
        p["id"],
        "R. Owner",
        accept_diff=True,
        note="confirmed with finance",
    )
    assert out["new_version"] == 2
    entry = yaml.safe_load((home / "overlay.yaml").read_text())["mrr"][0]
    assert entry["approved_by"] == "R. Owner" and entry["proposal_id"] == p["id"]
    assert catalog.load_catalog(home / "overlay.yaml")["mrr"].version == 2
    done = proposals.get_proposal(home / "proposals.json", p["id"])
    assert done["status"] == "approved" and done["decided_by"] == "R. Owner"
    with pytest.raises(ProposalError, match="already approved"):
        proposals.reject(home / "proposals.json", p["id"], "someone")


def test_approval_needs_a_named_person(ctx):
    home, m, sql = ctx
    p = _create(home, m, sql)
    with pytest.raises(ProposalError, match="named person"):
        proposals.approve(
            home / "proposals.json",
            home / "overlay.yaml",
            home / "warehouse.db",
            m,
            p["id"],
            "  ",
            accept_diff=True,
        )


def test_stale_proposal_cannot_be_applied_to_a_newer_version(ctx):
    home, m, sql = ctx
    p = _create(home, m, sql)
    newer = catalog.load_catalog()["mrr"]
    newer.version = 5
    with pytest.raises(ProposalError, match="re-propose"):
        proposals.approve(
            home / "proposals.json",
            home / "overlay.yaml",
            home / "warehouse.db",
            newer,
            p["id"],
            "owner",
            accept_diff=True,
        )


def test_a_proposal_that_changes_nothing_passes_the_gate_without_flag(home, metrics):
    m = metrics["win_rate"]
    sql = freshness.inject_predicates(m.sql, ["d.amount > 0"])  # every deal amount is positive
    p = _create(home, m, sql, reason="Explicitly exclude zero-value deals.")
    out = proposals.approve(
        home / "proposals.json",
        home / "overlay.yaml",
        home / "warehouse.db",
        m,
        p["id"],
        "owner",
    )
    assert out["impact"]["changed"] == 0
