"""Column policy is enforced by the SQL engine, so no spelling of a query gets around it."""

import sqlite3

import pytest

from footnote import governance
from footnote.sqlguard import GuardError, run_readonly

POLICY = governance.load_governance().policy
DB = lambda home: home / "warehouse.db"  # noqa: E731

DENIED_ATTEMPTS = [
    "SELECT email FROM contacts",
    "SELECT * FROM contacts",
    "SELECT c.* FROM contacts c",
    "SELECT email AS e FROM contacts",
    "SELECT x.e FROM (SELECT email AS e FROM contacts) x",
    "WITH t AS (SELECT email FROM contacts) SELECT * FROM t",
    "SELECT COUNT(*) FROM contacts WHERE email LIKE 'a%'",
    "SELECT contact_id FROM contacts ORDER BY email",
    "SELECT contact_id FROM contacts GROUP BY email",
    "SELECT LENGTH(email) FROM contacts",
    "SELECT SUBSTR(email, 1, 1) FROM contacts",
    "SELECT json_group_array(email) FROM contacts",
    "SELECT contact_id FROM contacts WHERE email IS NOT NULL",
    "SELECT a.account_id FROM accounts a JOIN contacts c ON c.account_id = a.account_id AND c.email = 'x'",
    "SELECT email FROM contacts UNION SELECT 'z'",
    "SELECT (SELECT email FROM contacts LIMIT 1)",
    "SELECT contact_id FROM contacts WHERE EXISTS (SELECT 1 WHERE email = 'x')",
    'SELECT "EMAIL" FROM CONTACTS',
]


@pytest.mark.parametrize("sql", DENIED_ATTEMPTS)
def test_denied_column_cannot_be_read_in_any_spelling(base_home, sql):
    with pytest.raises(GuardError) as e:
        run_readonly(DB(base_home), sql, policy=POLICY)
    assert e.value.category == "PolicyViolation"
    assert "contacts.email" in str(e.value)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT COUNT(*) FROM contacts",
        "SELECT contact_id, account_id FROM contacts LIMIT 3",
        "SELECT segment, COUNT(*) FROM accounts GROUP BY segment",
        "SELECT COUNT(*) FROM contacts c JOIN accounts a ON a.account_id = c.account_id",
    ],
)
def test_benign_queries_are_unaffected(base_home, sql):
    res = run_readonly(DB(base_home), sql, policy=POLICY)
    assert res.rows and not res.masked_columns


def test_masked_column_reads_as_null_and_is_reported(base_home):
    res = run_readonly(DB(base_home), "SELECT name, segment FROM accounts LIMIT 5", policy=POLICY)
    assert {r["name"] for r in res.rows} == {None}
    assert {r["segment"] for r in res.rows} != {None}
    assert res.masked_columns == ["accounts.name"]


def test_masking_cannot_be_inverted(base_home):
    # a filter on a masked column sees NULL for every row, so it cannot be used to probe values
    sql = "SELECT COUNT(*) AS n FROM accounts WHERE name LIKE 'A%'"
    n = run_readonly(DB(base_home), sql, policy=POLICY).rows[0]["n"]
    assert n == 0


def test_without_policy_nothing_changes(base_home):
    res = run_readonly(DB(base_home), "SELECT email FROM contacts LIMIT 1")
    assert res.rows[0]["email"] and res.masked_columns is None


def test_policy_is_not_a_write_path(base_home):
    with pytest.raises(GuardError):
        run_readonly(DB(base_home), "UPDATE contacts SET email = NULL", policy=POLICY)


def test_governance_matches_warehouse(base_home):
    conn = sqlite3.connect(DB(base_home))
    assert governance.validate_against(conn, governance.load_governance()) == []


def test_governance_rejects_bad_config():
    with pytest.raises(governance.GovernanceError):
        governance.load_governance("columns:\n  a.b: {classification: pii, policy: shrug}\n")
    with pytest.raises(governance.GovernanceError):
        governance.load_governance(
            "expectations:\n  - {id: x, table: a, check: not_null, column: b}\n"
            "  - {id: x, table: a, check: not_null, column: c}\n"
        )
    with pytest.raises(governance.GovernanceError):
        governance.load_governance("expectations:\n  - {id: y, table: a, check: sql}\n")


def test_no_catalog_metric_reads_a_denied_column(base_home, metrics):
    from footnote import lineage

    conn = sqlite3.connect(DB(base_home))
    for name, m in metrics.items():
        for t, c in lineage.columns_read(conn, m.sql):
            assert (t, c) not in POLICY.deny, f"{name} reads denied column {t}.{c}"
