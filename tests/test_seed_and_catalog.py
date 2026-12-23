import hashlib
import sqlite3

import pytest
import yaml

from footnote import catalog, seed


def _digest(path):
    conn = sqlite3.connect(path)
    h = hashlib.sha256()
    for line in conn.iterdump():
        h.update(line.encode())
    conn.close()
    return h.hexdigest()


def test_seed_is_deterministic(tmp_path):
    a = seed.build(tmp_path / "a.db")
    b = seed.build(tmp_path / "b.db")
    assert _digest(a) == _digest(b)


def test_seed_has_the_scenario_ingredients(base_home):
    conn = sqlite3.connect(base_home / "warehouse.db")
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE is_test = 1").fetchone()[0] > 0
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE segment = 'Partner'").fetchone()[0] > 0
    # several attendees from one account, so a naive join double-counts
    multi = conn.execute(
        """SELECT COUNT(*) FROM (SELECT r.event_id, c.account_id, COUNT(*) n FROM event_registrations r
           JOIN contacts c ON c.contact_id = r.contact_id WHERE r.status='attended' GROUP BY 1,2 HAVING n > 1)"""
    ).fetchone()[0]
    assert multi > 0


def test_packaged_catalog_is_valid(metrics, base_home):
    assert len(metrics) == 8
    conn = sqlite3.connect(base_home / "warehouse.db")
    for m in metrics.values():
        catalog.check_sql_compiles(conn, m)
        assert m.rules, m.name


def test_params_must_match_sql_placeholders():
    raw = {
        "metrics": [
            {
                "name": "x",
                "title": "X",
                "description": "d",
                "owner": "o",
                "version": 1,
                "params": {"a": {"type": "date"}},
                "rules": ["r"],
                "tables": ["t"],
                "sql": "SELECT :a, :b",
            }
        ]
    }
    with pytest.raises(catalog.CatalogError, match="do not match"):
        catalog.load_catalog(text=yaml.safe_dump(raw))


def test_missing_keys_and_duplicates_rejected():
    with pytest.raises(catalog.CatalogError, match="missing keys"):
        catalog.load_catalog(text=yaml.safe_dump({"metrics": [{"name": "x"}]}))
    ok = {
        "name": "x",
        "title": "X",
        "description": "d",
        "owner": "o",
        "version": 1,
        "params": {},
        "rules": ["r"],
        "tables": ["t"],
        "sql": "SELECT 1",
    }
    with pytest.raises(catalog.CatalogError, match="duplicate"):
        catalog.load_catalog(text=yaml.safe_dump({"metrics": [ok, ok]}))
    with pytest.raises(catalog.CatalogError, match="at least one rule"):
        catalog.load_catalog(text=yaml.safe_dump({"metrics": [{**ok, "rules": []}]}))


def test_overlay_applies_versions_in_order(tmp_path):
    overlay = tmp_path / "o.yaml"
    new_sql = catalog.load_catalog()["win_rate"].sql.replace("d.is_renewal = 0", "d.is_renewal = 0 AND d.amount > 0")
    overlay.write_text(
        yaml.safe_dump(
            {
                "win_rate": [
                    {
                        "version": 2,
                        "sql": new_sql,
                        "approved_at": "2026-12-10T00:00:00+00:00",
                        "approved_by": "tester",
                        "reason": "r",
                    }
                ]
            }
        )
    )
    m = catalog.load_catalog(overlay)["win_rate"]
    assert m.version == 2 and "d.amount > 0" in m.sql
    assert m.history[-1]["approved_by"] == "tester"
