"""A data incident, handled through the MCP tools. No language model: a script plays the agent's part.

An upstream job starts writing NULL into subscriptions.ended_at. The script (1) shows the metric looked healthy,
(2) lets the quality check notice, (3) asks what else depends on the column, (4) shows the governance policy
stopping a read of personal data, with the engine as the enforcer.

    python examples/incident_demo.py
"""

import json
import sqlite3
import tempfile
from pathlib import Path

import anyio
from mcp.client import Client

from footnote import catalog, querylog, seed
from footnote.server import create_server


async def call(c: Client, name: str, args: dict | None = None) -> dict:
    return json.loads((await c.call_tool(name, args or {})).content[0].text)


def step(title: str) -> None:
    print(f"\n## {title}")


async def main() -> None:
    home = Path(tempfile.mkdtemp(prefix="footnote-incident-"))
    seed.build(home / "warehouse.db")
    querylog.write_log(home / "query_log.jsonl", querylog.build_synthetic_log(catalog.load_catalog()))
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        step("1. Before the incident: trust signals on churned_mrr")
        t = (await call(c, "get_metric", {"name": "churned_mrr"}))["trust"]
        print(json.dumps({k: t[k] for k in ("owner", "status", "golden_questions", "failing_data_quality_checks")}))
        before = await call(c, "run_metric", {"name": "churned_mrr", "params": {"start": "2026-05-01", "end": "2026-05-31"}})
        print(f"churned_mrr for May 2026 = {before['value']}")

        step("2. Before anything breaks: impact_of_change(subscriptions.ended_at), simulated on a throwaway copy")
        imp = await call(c, "impact_of_change", {"table": "subscriptions", "column": "ended_at"})
        for n, d in imp["detail"].items():
            ex = d["example"]
            head = f"  {n}: {d['changed']}/{d['questions']} golden answers change"
            print(f"{head}, e.g. {ex['before']} -> {ex['after']}  (owner {imp['owners'][n]})")
        print(f"  unaffected: {imp['unaffected_metrics']}")
        print(f"  lineage covers every affected metric: {imp['lineage_covers_every_affected_metric']}")

        step("3. Incident: an upstream job nulls out subscriptions.ended_at and writes a negative MRR")
        conn = sqlite3.connect(home / "warehouse.db")
        conn.execute("UPDATE subscriptions SET ended_at = NULL WHERE ended_at IS NOT NULL")
        conn.execute("UPDATE subscriptions SET mrr = -1 WHERE rowid IN (SELECT rowid FROM subscriptions LIMIT 2)")
        conn.commit()
        conn.close()
        after = await call(c, "run_metric", {"name": "churned_mrr", "params": {"start": "2026-05-01", "end": "2026-05-31"}})
        print(f"churned_mrr for May 2026 now = {after['value']}   (the query still 'works'; the number is just wrong)")

        step("4. check_data_quality: what the declared checks see")
        dq = await call(c, "check_data_quality", {})
        print(f"{dq['passing']}/{dq['checked']} checks pass; metrics at risk: {dq['metrics_at_risk']}")
        for r in dq["results"]:
            if r["status"] != "pass":
                print(f"  FAIL {r['id']}: {r['violations']} violating rows, metrics at risk {r.get('metrics_at_risk')}")
        print("  note: no declared check covers the nulled ended_at, so the report cannot see that part. That is a real limit.")

        step("5. get_metric now carries the warning an agent should read before answering")
        t = (await call(c, "get_metric", {"name": "mrr"}))["trust"]
        print(json.dumps({k: t[k] for k in ("status", "failing_data_quality_checks")}))

        step("6. Governance: an agent tries to read personal data through its own SQL")
        for sql in (
            "SELECT email FROM contacts LIMIT 3",
            "SELECT COUNT(*) AS n FROM contacts WHERE email LIKE '%@%'",
            "SELECT COUNT(*) AS n FROM contacts",
        ):
            r = await call(c, "run_query", {"sql": sql})
            print(
                f"  {sql}\n    -> "
                + (f"{r['error']['category']}: {r['error']['message']}" if not r["ok"] else f"ok, rows={r['rows']}")
            )
        r = await call(c, "run_query", {"sql": "SELECT name, segment FROM accounts LIMIT 2"})
        print(f"  masked read: {r['rows']}  masked_columns={r['masked_columns']}")


if __name__ == "__main__":
    anyio.run(main)
