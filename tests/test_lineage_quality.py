import sqlite3

import pytest

from footnote import governance, lineage, quality

GOV = governance.load_governance()


def conn_for(home):
    return sqlite3.connect(f"file:{(home / 'warehouse.db').as_posix()}?mode=ro", uri=True)


def test_columns_read_sees_filters_joins_and_star(base_home):
    c = conn_for(base_home)
    cols = lineage.columns_read(
        c, "SELECT a.segment FROM accounts a JOIN deals d ON d.account_id = a.account_id WHERE d.stage = 'won'"
    )
    assert {("accounts", "segment"), ("accounts", "account_id"), ("deals", "account_id"), ("deals", "stage")} <= cols
    star = lineage.columns_read(c, "SELECT * FROM events")
    assert ("events", "event_date") in star


def test_columns_read_sees_through_subquery_and_cte(base_home):
    c = conn_for(base_home)
    cols = lineage.columns_read(c, "WITH t AS (SELECT amount AS a FROM deals) SELECT SUM(a) FROM (SELECT * FROM t)")
    assert ("deals", "amount") in cols


def test_columns_read_does_not_execute_or_leak_authorizer(base_home):
    c = conn_for(base_home)
    lineage.columns_read(c, "SELECT COUNT(*) FROM deals")
    assert c.execute("SELECT COUNT(*) FROM deals").fetchone()[0] > 0  # authorizer cleared afterwards


def test_metric_lineage_shape(base_home, metrics):
    out = lineage.metric_lineage(conn_for(base_home), metrics["mrr"])
    assert "subscriptions" in out["tables"] and "mrr" in out["columns_by_table"]["subscriptions"]


def test_simulate_null_out_hits_the_metrics_that_read_it(base_home, metrics):
    sim = lineage.simulate_change(base_home / "warehouse.db", metrics, "subscriptions", "ended_at")
    assert "mrr" in sim["metrics_affected"]
    assert "win_rate" in sim["unaffected_metrics"]


def test_simulate_does_not_touch_the_real_warehouse(base_home, metrics):
    before = (base_home / "warehouse.db").read_bytes()
    lineage.simulate_change(base_home / "warehouse.db", metrics, "deals", "amount", "drop_column")
    assert (base_home / "warehouse.db").read_bytes() == before


def test_simulate_drop_and_rename_break_readers(base_home, metrics):
    for change in ("drop_column", "rename_column"):
        sim = lineage.simulate_change(base_home / "warehouse.db", metrics, "deals", "amount", change)
        assert "new_logo_bookings" in sim["metrics_affected"]
        assert sim["detail"]["new_logo_bookings"]["errors"] > 0


def test_simulate_validates_input(base_home, metrics):
    with pytest.raises(LookupError):
        lineage.simulate_change(base_home / "warehouse.db", metrics, "deals", "nope")
    with pytest.raises(ValueError):
        lineage.simulate_change(base_home / "warehouse.db", metrics, "deals", "amount", "explode")


def test_lineage_is_sound_for_every_column(base_home, metrics):
    """Nulling any column must never change a metric that lineage says does not read it."""
    db = base_home / "warehouse.db"
    by_metric = lineage.metric_columns(conn_for(base_home), metrics)
    c = conn_for(base_home)
    checked = 0
    for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
        for col in [r[1] for r in c.execute(f'PRAGMA table_info("{t}")')]:
            try:
                sim = lineage.simulate_change(db, metrics, t, col, "null_out")
            except ValueError:  # primary keys cannot be nulled
                sim = lineage.simulate_change(db, metrics, t, col, "rename_column")
            readers = set(lineage.readers_of(t, col, by_metric))
            assert set(sim["metrics_affected"]) <= readers, (
                f"{t}.{col}: changed {sim['metrics_affected']} but lineage says {readers}"
            )
            checked += 1
    assert checked > 30


def test_quality_passes_on_clean_data(base_home, metrics):
    mc = lineage.metric_columns(conn_for(base_home), metrics)
    res = quality.run_checks(base_home / "warehouse.db", GOV, metric_columns=mc)
    assert res["failing"] == 0 and res["checked"] == len(GOV.expectations)


def test_quality_catches_corruption_and_names_metrics(home, metrics):
    c = sqlite3.connect(home / "warehouse.db")
    c.execute("UPDATE deals SET amount = -5 WHERE rowid IN (SELECT rowid FROM deals LIMIT 3)")
    c.execute("UPDATE subscriptions SET account_id = 'ghost' WHERE rowid IN (SELECT rowid FROM subscriptions LIMIT 2)")
    c.commit()
    mc = lineage.metric_columns(c, metrics)
    c.close()
    res = quality.run_checks(home / "warehouse.db", GOV, metric_columns=mc)
    failing = {r["id"]: r for r in res["results"] if r["status"] == "fail"}
    assert failing["deals_amount_nonnegative"]["violations"] == 3
    assert failing["subs_account_exists"]["violations"] == 2
    assert "new_logo_bookings" in res["metrics_at_risk"] and "mrr" in res["metrics_at_risk"]


def test_quality_table_filter(base_home):
    res = quality.run_checks(base_home / "warehouse.db", GOV, table="deals")
    assert res["checked"] and all(r["table"] == "deals" for r in res["results"])


def test_quality_reports_error_for_broken_check(base_home):
    gov = governance.load_governance("expectations:\n  - {id: bad, table: deals, check: not_null, column: nope}\n")
    res = quality.run_checks(base_home / "warehouse.db", gov)
    assert res["results"][0]["status"] == "error"
