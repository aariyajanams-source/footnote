"""A scripted walk through the ladder, with a person approving at the end.

This is a plain script driving the MCP server through a real MCP client. There is no language model
in it: it shows what a model sees and in what order, not how a model reasons.

    python examples/demo_session.py
"""

import json
import tempfile
from pathlib import Path

import anyio
from mcp.client import Client

from footnote import catalog, querylog, seed
from footnote.cli import run as cli
from footnote.server import create_server


def show(title: str, obj: dict, keep: tuple[str, ...] | None = None) -> None:
    body = {k: v for k, v in obj.items() if keep is None or k in keep}
    print(f"\n## {title}\n{json.dumps(body, indent=2)[:1400]}")


async def call(c: Client, name: str, args: dict | None = None) -> dict:
    return json.loads((await c.call_tool(name, args or {})).content[0].text)


async def main() -> None:
    home = Path(tempfile.mkdtemp(prefix="footnote-demo-"))
    seed.build(home / "warehouse.db")
    querylog.write_log(home / "query_log.jsonl", querylog.build_synthetic_log(catalog.load_catalog()))
    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        q = "What was our MRR on 2026-06-30?"
        print(f"Question: {q}")
        r = await call(c, "search_metrics", {"query": q, "limit": 3})
        show(
            "1. search_metrics (cheap)",
            {"results": [(x["name"], x["score"]) for x in r["results"]]},
        )
        r = await call(c, "get_metric", {"name": "mrr"})
        show(
            "2. get_metric: the rules an agent cannot guess from the schema",
            r["metric"],
            ("name", "version", "rules"),
        )
        r = await call(c, "run_metric", {"name": "mrr", "params": {"as_of": "2026-06-30"}})
        show("3. run_metric", r, ("metric", "version", "value", "unit", "params"))

        f = await call(c, "check_metric_freshness", {"name": "mrr"})
        show(
            "4. check_metric_freshness: analysts now filter something the definition lacks",
            f,
            ("status", "candidates_missing_from_catalog"),
        )
        print(
            "\n   impact on the golden probes:",
            {k: f["impact"][k] for k in ("probes", "changed")},
        )

        p = await call(
            c,
            "propose_metric_update",
            {
                "name": "mrr",
                "new_sql": f["suggested_sql"],
                "reason": "Partner accounts are billed through the reseller.",
            },
        )
        show("5. propose_metric_update (pending; the agent cannot approve)", p)

    print("\n## 6. A person reviews and decides (CLI)")
    print("$ footnote show p001")
    cli(["--home", str(home), "show", "p001"])
    print("\n$ footnote approve p001 --by 'R. Owner'")
    cli(["--home", str(home), "approve", "p001", "--by", "R. Owner"])
    print("\n$ footnote approve p001 --by 'R. Owner' --accept-diff")
    cli(["--home", str(home), "approve", "p001", "--by", "R. Owner", "--accept-diff"])

    mcp, _ = create_server(home)
    async with Client(mcp) as c:
        r = await call(c, "run_metric", {"name": "mrr", "params": {"as_of": "2026-06-30"}})
        show(
            "7. run_metric again: new version, new answer",
            r,
            ("metric", "version", "value"),
        )
        f = await call(c, "check_metric_freshness", {"name": "mrr"})
        show("8. check_metric_freshness again", f, ("status",))


if __name__ == "__main__":
    anyio.run(main)
