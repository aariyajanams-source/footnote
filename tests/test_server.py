import json
import sys

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from footnote import golden
from footnote.cli import run as cli_main
from footnote.server import create_server

pytestmark = pytest.mark.anyio


def payload(result):
    return json.loads(result.content[0].text)


async def call(client, name, args=None):
    return payload(await client.call_tool(name, args or {}))


async def test_tool_surface(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert {
        "search_metrics",
        "get_metric",
        "run_metric",
        "run_query",
        "get_example_sql",
        "check_metric_freshness",
        "propose_metric_update",
        "list_proposals",
        "list_tables",
        "describe_table",
        "list_metrics",
    } <= names
    # an agent can propose but must never be able to approve, apply, reject or delete
    assert not [n for n in names if any(w in n for w in ("approve", "apply", "reject", "delete", "write", "drop"))]


async def test_every_golden_question_is_answerable_through_the_protocol(home):
    """End to end: search, then run_metric over MCP, must reproduce each sealed answer."""
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        for q in golden.load_golden()["questions"]:
            params = {k: v for k, v in q["params"].items() if v is not None}
            r = await call(c, "run_metric", {"name": q["metric"], "params": params})
            assert r["ok"] and golden.grade(r["value"], q["answer"]), q["id"]
            assert r["version"] == 1 and r["rules_applied"]


async def test_validation_errors_are_structured_and_recoverable(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "run_metric", {"name": "mrr", "params": {}})
        assert not r["ok"] and r["error"]["category"] == "ValidationError" and "as_of" in r["error"]["message"]
        r = await call(c, "run_metric", {"name": "mrr", "params": {"as_of": "May 31"}})
        assert r["error"]["category"] == "ValidationError"
        r = await call(
            c,
            "run_metric",
            {"name": "mrr", "params": {"as_of": "2026-05-31", "segment": "Giant"}},
        )
        assert "one of" in r["error"]["message"]
        r = await call(
            c,
            "run_metric",
            {"name": "mrr", "params": {"as_of": "2026-05-31", "bogus": 1}},
        )
        assert "unknown parameter" in r["error"]["message"]
        r = await call(c, "get_metric", {"name": "mrrr"})
        assert r["error"]["category"] == "NotFound" and r["error"]["did_you_mean"] == ["mrr"]
        r = await call(c, "search_metrics", {"query": "zzzz"})
        assert r["ok"] and r["results"] == [] and "mrr" in r["available"]
        r = await call(c, "search_metrics", {"query": " "})
        assert r["error"]["category"] == "ValidationError"


async def test_run_query_is_read_only_and_capped(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "run_query", {"sql": "DELETE FROM accounts"})
        assert not r["ok"] and r["error"]["category"] == "ReadOnlyViolation"
        r = await call(c, "run_query", {"sql": "SELECT account_id FROM accounts", "max_rows": 5})
        assert r["ok"] and r["row_count"] == 5 and r["truncated"]
        r = await call(c, "run_query", {"sql": "SELECT COUNT(*) AS n FROM accounts"})
        assert r["rows"] == [{"n": 400}]


async def test_schema_tools(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        t = await call(c, "list_tables")
        assert {x["table"] for x in t["tables"]} >= {
            "accounts",
            "deals",
            "subscriptions",
        }
        d = await call(c, "describe_table", {"table": "deals"})
        assert "is_renewal" in {col["name"] for col in d["columns"]} and len(d["sample_rows"]) == 3
        r = await call(c, "describe_table", {"table": "dealz"})
        assert r["error"]["category"] == "NotFound" and "deals" in r["error"]["did_you_mean"]
        r = await call(c, "describe_table", {"table": "deals; DROP TABLE x"})
        assert r["error"]["category"] == "ValidationError"


async def test_examples_and_freshness(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        ex = await call(c, "get_example_sql", {"metric": "mrr", "limit": 2})
        assert ex["ok"] and len(ex["examples"]) == 2 and ex["examples"][0]["reuse_count"] >= ex["examples"][1]["reuse_count"]
        f = await call(c, "check_metric_freshness", {"name": "mrr"})
        assert f["status"] == "possibly_stale" and "Partner" in f["suggested_sql"] and f["impact"]["changed"] == 1
        ok = await call(c, "check_metric_freshness", {"name": "win_rate"})
        assert ok["status"] == "no_drift_detected"


async def test_propose_then_human_approval_changes_what_the_running_server_serves(home, capsys):
    mcp, rt = create_server(home)
    async with Client(mcp) as c:
        f = await call(c, "check_metric_freshness", {"name": "mrr"})
        p = await call(
            c,
            "propose_metric_update",
            {
                "name": "mrr",
                "new_sql": f["suggested_sql"],
                "reason": "Partner accounts are billed through the reseller.",
            },
        )
        assert p["ok"] and p["status"] == "pending" and p["proposal_id"] == "p001"
        before = await call(c, "run_metric", {"name": "mrr", "params": {"as_of": "2026-06-30"}})
        assert before["version"] == 1  # a proposal changes nothing by itself
        # the person, not the agent, decides
        assert cli_main(["--home", str(home), "approve", "p001", "--by", "R. Owner"]) == 2  # gate: answers change
        assert (
            cli_main(
                [
                    "--home",
                    str(home),
                    "approve",
                    "p001",
                    "--by",
                    "R. Owner",
                    "--accept-diff",
                ]
            )
            == 0
        )
        after = await call(c, "run_metric", {"name": "mrr", "params": {"as_of": "2026-06-30"}})
        assert after["version"] == 2 and after["value"] < before["value"]
        m = await call(c, "get_metric", {"name": "mrr"})
        assert m["metric"]["history"][-1]["approved_by"] == "R. Owner"
        lp = await call(c, "list_proposals", {"status": "approved"})
        assert [x["id"] for x in lp["proposals"]] == ["p001"]
        again = await call(c, "check_metric_freshness", {"name": "mrr"})
        assert again["status"] == "no_drift_detected"  # the definition now matches how analysts query it


async def test_invalid_proposals_are_refused_with_a_reason(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(
            c,
            "propose_metric_update",
            {"name": "mrr", "new_sql": "SELECT 1", "reason": "because I said so"},
        )
        assert not r["ok"] and r["error"]["category"] == "ValidationError"


async def test_traces_record_calls_but_never_sql_or_parameters(home):
    mcp, rt = create_server(home)
    secret = "2026-05-31"
    async with Client(mcp) as c:
        await call(c, "run_metric", {"name": "mrr", "params": {"as_of": secret}})
        await call(c, "run_query", {"sql": "SELECT 'sensitive-literal' AS x"})
        await call(c, "run_query", {"sql": "DROP TABLE accounts"})
    raw = rt.paths.traces.read_text()
    recs = [json.loads(line) for line in raw.splitlines()]
    assert [r["tool"] for r in recs] == ["run_metric", "run_query", "run_query"]
    assert [r["status"] for r in recs] == ["success", "success", "error"]
    assert recs[2]["error_category"] == "ReadOnlyViolation"
    assert all(r["latency_ms"] >= 0 and r["response_tokens_est"] > 0 and len(r["args_hash"]) == 12 for r in recs)
    assert secret not in raw and "sensitive-literal" not in raw and "DROP" not in raw


async def test_missing_warehouse_gives_a_setup_hint(tmp_path):
    mcp, _ = create_server(tmp_path)
    async with Client(mcp) as c:
        r = await call(c, "run_metric", {"name": "mrr", "params": {"as_of": "2026-05-31"}})
        assert r["error"]["category"] == "SourceUnavailable" and "seed" in r["error"]["hint"]


async def test_resource_and_prompt(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        res = await c.read_resource("metric://catalog")
        assert len(json.loads(res.contents[0].text)) == 8
        pr = await c.get_prompt("answer-a-metric-question", {"question": "What was MRR?"})
        assert "run_metric" in pr.messages[0].content.text


async def test_real_stdio_transport(home):
    """Launch the server as a subprocess, as an MCP client such as Claude Code would."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "footnote.cli", "--home", str(home), "serve"],
    )
    async with Client(params) as c:
        r = await call(
            c,
            "run_metric",
            {
                "name": "win_rate",
                "params": {"start": "2026-04-01", "end": "2026-06-30"},
            },
        )
        assert r["ok"] and 0 < r["value"] < 1


async def test_new_tools_are_present_and_still_read_only(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert {"get_lineage", "impact_of_change", "check_data_quality"} <= set(tools)
    for n, t in tools.items():
        assert t.annotations.read_only_hint is (n != "propose_metric_update"), n


async def test_run_query_enforces_policy_over_the_protocol(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "run_query", {"sql": "SELECT email FROM contacts"})
        assert not r["ok"] and r["error"]["category"] == "PolicyViolation" and "contacts.email" in r["error"]["message"]
        r = await call(c, "run_query", {"sql": "SELECT name, segment FROM accounts LIMIT 2"})
        assert r["ok"] and r["masked_columns"] == ["accounts.name"] and r["rows"][0]["name"] is None and "warning" in r
        r = await call(c, "run_query", {"sql": "SELECT COUNT(*) AS n FROM contacts"})
        assert r["ok"] and r["rows"][0]["n"] > 0 and "masked_columns" not in r


async def test_describe_table_labels_and_hides_governed_values(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "describe_table", {"table": "contacts"})
        email = next(x for x in r["columns"] if x["name"] == "email")
        assert email["policy"] == "deny" and email["classification"] == "pii"
        assert all(row["email"] == "<restricted>" for row in r["sample_rows"])
        r = await call(c, "describe_table", {"table": "accounts"})
        assert all(row["name"] is None for row in r["sample_rows"])


async def test_get_metric_has_trust_block(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "get_metric", {"name": "mrr"})
    t = r["trust"]
    assert t["status"] == "ok" and t["golden_questions"] == 5 and t["restricted_columns_read"] == []
    assert "subscriptions.mrr" in t["columns_read"] and t["failing_data_quality_checks"] == []


async def test_trust_status_flips_when_data_breaks(home):
    import sqlite3

    conn = sqlite3.connect(home / "warehouse.db")
    conn.execute("UPDATE subscriptions SET mrr = -1 WHERE rowid IN (SELECT rowid FROM subscriptions LIMIT 1)")
    conn.commit()
    conn.close()
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "get_metric", {"name": "mrr"})
        assert r["trust"]["status"] == "attention" and "subs_mrr_nonnegative" in r["trust"]["failing_data_quality_checks"]
        dq = await call(c, "check_data_quality", {})
        assert dq["failing"] >= 1 and "mrr" in dq["metrics_at_risk"]


async def test_impact_and_lineage_tools(home):
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "impact_of_change", {"table": "subscriptions", "column": "ended_at"})
        assert r["ok"] and {"mrr", "churned_mrr"} <= set(r["metrics_affected"]) and r["lineage_covers_every_affected_metric"]
        assert r["owners"]["mrr"]
        r = await call(c, "impact_of_change", {"table": "deals", "column": "nope"})
        assert not r["ok"] and r["error"]["category"] == "NotFound"
        r = await call(c, "impact_of_change", {"table": "deals", "column": "amount", "change": "explode"})
        assert not r["ok"] and r["error"]["category"] == "ValidationError"
        r = await call(c, "get_lineage", {"metric": "win_rate"})
        assert r["ok"] and "deals" in r["tables"]
        r = await call(c, "get_lineage", {"metric": "mrrr"})
        assert not r["ok"] and r["error"]["did_you_mean"]
        r = await call(c, "check_data_quality", {"table": "nope"})
        assert not r["ok"] and r["error"]["category"] == "NotFound"


async def test_tool_descriptions_have_no_docstring_indentation(home):
    # 3.11/3.12 keep docstring indentation; it would cost an agent tokens and make descriptions differ by Python version
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        for t in (await c.list_tools()).tools:
            assert t.description and not any(line.startswith(" ") for line in t.description.splitlines()), t.name


async def test_trust_cache_invalidates_when_the_warehouse_changes(home):
    import sqlite3

    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        assert (await call(c, "get_metric", {"name": "mrr"}))["trust"]["status"] == "ok"
        conn = sqlite3.connect(home / "warehouse.db")
        conn.execute("UPDATE subscriptions SET mrr = -1 WHERE rowid IN (SELECT rowid FROM subscriptions LIMIT 1)")
        conn.commit()
        conn.close()
        assert (await call(c, "get_metric", {"name": "mrr"}))["trust"]["status"] == "attention"


async def test_trust_cache_sees_writes_in_wal_mode(home):
    import sqlite3

    conn = sqlite3.connect(home / "warehouse.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        assert (await call(c, "get_metric", {"name": "mrr"}))["trust"]["status"] == "ok"
        conn.execute("UPDATE subscriptions SET mrr = -1 WHERE rowid IN (SELECT rowid FROM subscriptions LIMIT 1)")
        conn.commit()  # stays in the -wal file; the main file is untouched until a checkpoint
        assert (await call(c, "get_metric", {"name": "mrr"}))["trust"]["status"] == "attention"
    conn.close()
