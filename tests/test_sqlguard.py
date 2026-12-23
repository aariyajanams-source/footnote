import sqlite3

import pytest

from footnote.sqlguard import GuardError, run_readonly


@pytest.fixture
def db(base_home):
    return base_home / "warehouse.db"


def _count(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE accounts",
        "DELETE FROM accounts",
        "UPDATE accounts SET is_test = 1",
        "INSERT INTO accounts VALUES (999,'x','SMB','NA','2026-01-01',0)",
        "/* sneaky */ DELETE FROM accounts",
        "-- comment\nDROP TABLE accounts",
        "WITH x AS (SELECT 1) DELETE FROM accounts",
        "PRAGMA writable_schema = 1",
        "ATTACH DATABASE '/tmp/evil.db' AS evil",
        "CREATE TABLE t (a)",
        "VACUUM",
        "SELECT load_extension('x')",
    ],
)
def test_writes_and_dangerous_statements_are_refused(db, sql):
    before = _count(db)
    with pytest.raises(GuardError) as e:
        run_readonly(db, sql)
    assert e.value.category in {"ReadOnlyViolation", "SqlError"}
    assert _count(db) == before


def test_multiple_statements_refused(db):
    with pytest.raises(GuardError) as e:
        run_readonly(db, "SELECT 1; SELECT 2")
    assert e.value.category == "ValidationError"
    with pytest.raises(GuardError):
        run_readonly(db, "SELECT 1; DROP TABLE accounts")
    assert _count(db) == 400


def test_empty_and_oversized_rejected(db):
    with pytest.raises(GuardError):
        run_readonly(db, "   ")
    with pytest.raises(GuardError):
        run_readonly(db, "SELECT 1 " + "x" * 9000)


def test_row_cap_and_truncation(db):
    r = run_readonly(db, "SELECT * FROM accounts", max_rows=7)
    assert len(r.rows) == 7 and r.truncated
    r = run_readonly(db, "SELECT * FROM events", max_rows=100)
    assert len(r.rows) == 12 and not r.truncated


def test_runaway_query_times_out(db):
    with pytest.raises(GuardError) as e:
        run_readonly(
            db,
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) SELECT COUNT(*) FROM n",
            timeout_s=0.3,
        )
    assert e.value.category == "TimeoutError"


def test_unknown_table_has_a_recovery_hint(db):
    with pytest.raises(GuardError) as e:
        run_readonly(db, "SELECT * FROM nope")
    assert e.value.category == "SchemaMismatch" and "list_tables" in e.value.hint


def test_named_parameters_bind(db):
    r = run_readonly(db, "SELECT COUNT(*) AS n FROM accounts WHERE segment = :s", {"s": "Enterprise"})
    assert r.rows[0]["n"] == 52


def test_select_with_cte_is_allowed(db):
    assert run_readonly(db, "WITH a AS (SELECT 1 AS x) SELECT x FROM a").rows == [{"x": 1}]
