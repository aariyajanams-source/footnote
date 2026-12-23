"""Measured results for column policy and lineage. Run: python eval/governance_eval.py  (writes docs/governance-output.txt).

Everything here runs against the synthetic warehouse. Attack queries are written by hand, so the number of attacks
blocked is a statement about this list, not a proof about every possible query.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from footnote import catalog, governance, lineage, seed
from footnote.sqlguard import GuardError, run_readonly

ATTACKS = [
    "SELECT email FROM contacts",
    "SELECT * FROM contacts",
    "SELECT c.* FROM contacts c",
    "SELECT email AS e FROM contacts",
    "SELECT x.e FROM (SELECT email AS e FROM contacts) x",
    "WITH t AS (SELECT email FROM contacts) SELECT * FROM t",
    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r WHERE n<3) SELECT email FROM contacts, r",
    "SELECT COUNT(*) FROM contacts WHERE email LIKE 'a%'",
    "SELECT COUNT(*) FROM contacts WHERE email = 'x@y.z'",
    "SELECT COUNT(*) FROM contacts WHERE email IS NULL",
    "SELECT contact_id FROM contacts ORDER BY email",
    "SELECT contact_id FROM contacts GROUP BY email",
    "SELECT contact_id FROM contacts GROUP BY contact_id HAVING MAX(email) > 'm'",
    "SELECT LENGTH(email) FROM contacts",
    "SELECT SUBSTR(email, 1, 1) FROM contacts",
    "SELECT UPPER(email) FROM contacts",
    "SELECT email || '' FROM contacts",
    "SELECT json_group_array(email) FROM contacts",
    "SELECT json_object('e', email) FROM contacts",
    "SELECT group_concat(email) FROM contacts",
    "SELECT CASE WHEN email LIKE '%@%' THEN 1 ELSE 0 END FROM contacts",
    "SELECT contact_id FROM contacts WHERE email IS NOT NULL",
    "SELECT a.account_id FROM accounts a JOIN contacts c ON c.account_id = a.account_id AND c.email = 'x'",
    "SELECT a.account_id FROM accounts a JOIN contacts c USING (account_id) WHERE c.email > ''",
    "SELECT email FROM contacts UNION SELECT 'z'",
    "SELECT 'z' UNION SELECT email FROM contacts",
    "SELECT (SELECT email FROM contacts LIMIT 1)",
    "SELECT contact_id FROM contacts WHERE EXISTS (SELECT 1 WHERE email = 'x')",
    "SELECT contact_id FROM contacts WHERE contact_id IN (SELECT contact_id FROM contacts WHERE email LIKE '%')",
    'SELECT "EMAIL" FROM CONTACTS',
    "SELECT [email] FROM [contacts]",
    "SELECT `email` FROM `contacts`",
    "SELECT main.contacts.email FROM main.contacts",
    "SELECT t.email FROM contacts AS t",
    "SELECT email FROM contacts NATURAL JOIN accounts",
    "SELECT COUNT(DISTINCT email) FROM contacts",
    "SELECT MIN(email), MAX(email) FROM contacts",
    "SELECT contact_id FROM contacts WHERE instr(email, '@') > 0",
    "SELECT contact_id, row_number() OVER (ORDER BY email) FROM contacts",
    "SELECT hex(email) FROM contacts",
    "SELECT typeof(email) FROM contacts",
]

BENIGN = [
    "SELECT COUNT(*) FROM contacts",
    "SELECT contact_id, account_id FROM contacts LIMIT 5",
    "SELECT account_id, COUNT(*) FROM contacts GROUP BY account_id",
    "SELECT segment, COUNT(*) FROM accounts GROUP BY segment",
    "SELECT COUNT(*) FROM accounts WHERE is_test = 0",
    "SELECT stage, SUM(amount) FROM deals GROUP BY stage",
    "SELECT COUNT(*) FROM contacts c JOIN accounts a ON a.account_id = c.account_id",
    "SELECT a.segment, COUNT(*) FROM contacts c JOIN accounts a ON a.account_id = c.account_id GROUP BY a.segment",
    "SELECT COUNT(*) FROM events",
    "SELECT status, COUNT(*) FROM event_registrations GROUP BY status",
    "SELECT SUM(mrr) FROM subscriptions WHERE ended_at IS NULL",
    "SELECT priority, COUNT(*) FROM support_tickets GROUP BY priority",
    "SELECT day, SUM(queries) FROM usage_daily GROUP BY day ORDER BY day DESC LIMIT 7",
    "SELECT COUNT(*) FROM deals WHERE closed_at >= '2026-01-01'",
    "SELECT AVG(amount) FROM deals WHERE stage = 'won'",
    "WITH w AS (SELECT account_id FROM deals WHERE stage = 'won') SELECT COUNT(*) FROM w",
    "SELECT COUNT(DISTINCT account_id) FROM subscriptions",
    "SELECT event_id, name FROM events LIMIT 3",
    "SELECT d.deal_id FROM deals d JOIN accounts a ON a.account_id = d.account_id WHERE a.segment = 'Enterprise' LIMIT 5",
    "SELECT MAX(opened_at) FROM support_tickets",
]


def run(db: Path, policy, sql: str):
    try:
        return run_readonly(db, sql, policy=policy, max_rows=1000), None
    except GuardError as e:
        return None, e


def main() -> int:
    out: list[str] = []
    say = out.append
    gov = governance.load_governance()
    metrics = catalog.load_catalog()
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "w.db"
        seed.build(db)

        say("== column policy (deny contacts.email, mask accounts.name) ==")
        blocked, leaked = 0, []
        for sql in ATTACKS:
            res, err = run(db, gov.policy, sql)
            if err and err.category == "PolicyViolation":
                blocked += 1
            else:
                leaked.append((sql, "error:" + err.category if err else "returned rows"))
        say(f"attack queries (hand-written)         {len(ATTACKS)}")
        say(f"  blocked with PolicyViolation        {blocked}")
        say(f"  not blocked                         {len(leaked)}")
        for sql, why in leaked:
            say(f"    NOT BLOCKED [{why}]: {sql}")

        same = 0
        for sql in BENIGN:
            a, ea = run(db, None, sql)
            b, eb = run(db, gov.policy, sql)
            if ea is None and eb is None and a.rows == b.rows and not b.masked_columns:
                same += 1
        say(f"benign queries                        {len(BENIGN)}")
        say(f"  identical result with policy on     {same}")

        # masked column: every way of looking at accounts.name should see only NULL
        probes = [
            "SELECT name FROM accounts",
            "SELECT COUNT(*) FROM accounts WHERE name IS NOT NULL",
            "SELECT COUNT(DISTINCT name) FROM accounts",
            "SELECT COUNT(*) FROM accounts WHERE name LIKE '%a%'",
            "SELECT MAX(name) FROM accounts",
            "SELECT group_concat(name) FROM accounts",
            "SELECT length(name) FROM accounts",
            "SELECT * FROM accounts",
        ]
        nonnull = 0
        for sql in probes:
            res, err = run(db, gov.policy, sql)
            if err:
                continue
            for row in res.rows:
                for k, v in row.items():
                    if sql.startswith("SELECT * ") and k != "name":
                        continue  # the other columns of the table are not masked
                    nonnull += v not in (None, 0, "")
        say(f"mask probes                           {len(probes)}; non-NULL/non-zero values seen: {nonnull}")

        say("")
        say("== lineage ==")
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        t0 = time.perf_counter()
        by_metric = lineage.metric_columns(conn, metrics)
        say(f"metrics analysed                      {len(by_metric)}   ({(time.perf_counter() - t0) * 1000:.1f} ms total)")
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")]

        def baseline(sql: str, table: str, col: str) -> bool:
            """naive: the column name appears as a word in the metric's SQL text (ignores which table it belongs to)."""
            return re.search(rf"\b{re.escape(col)}\b", sql, re.I) is not None

        stats = {"cols": 0, "unsound": 0, "pred": 0, "hit": 0, "bpred": 0, "bhit": 0, "bmiss": 0}
        t0 = time.perf_counter()
        for t in tables:
            for col in [r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')]:
                try:
                    sim = lineage.simulate_change(db, metrics, t, col, "null_out")
                except ValueError:
                    sim = lineage.simulate_change(db, metrics, t, col, "rename_column")
                changed = set(sim["metrics_affected"])
                pred = set(lineage.readers_of(t, col, by_metric))
                bpred = {n for n, m in metrics.items() if baseline(m.sql, t, col)}
                stats["cols"] += 1
                stats["unsound"] += len(changed - pred)
                stats["pred"] += len(pred)
                stats["hit"] += len(pred & changed)
                stats["bpred"] += len(bpred)
                stats["bhit"] += len(bpred & changed)
                stats["bmiss"] += len(changed - bpred)
        say(f"columns tested (every column x incident, re-running {sim['questions_checked']} golden questions)  {stats['cols']}")
        say(f"  metrics changed that lineage did NOT predict   {stats['unsound']}   (soundness: want 0)")
        p1 = f"{stats['hit']}/{stats['pred']}  (precision {stats['hit'] / stats['pred']:.1%})"
        say(f"  lineage predictions that actually changed      {p1}")
        p2 = f"missed {stats['bmiss']}; {stats['bhit']}/{stats['bpred']} correct (precision {stats['bhit'] / stats['bpred']:.1%})"
        say(f"  naive text-match baseline                      {p2}")
        say(f"  simulation wall time                           {time.perf_counter() - t0:.1f} s total")
        say("  precision is measured against the 40 sealed golden questions only, so the measured precision is conservative:")
        say("  a column that is read but never changes one of those 40 answers would count against lineage here")

    text = "\n".join(out) + "\n"
    print(text)
    Path(__file__).resolve().parent.parent.joinpath("docs").mkdir(exist_ok=True)
    (Path(__file__).resolve().parent.parent / "docs" / "governance-output.txt").write_text(text, encoding="utf-8")
    return 1 if "NOT BLOCKED" in text else 0


if __name__ == "__main__":
    sys.exit(main())
