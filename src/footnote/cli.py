"""Command line: set up the demo, run the server, and the human side of the approval gate."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__, golden, governance, lineage, proposals, quality, querylog, seed, traces
from .catalog import CatalogError, check_sql_compiles, load_catalog
from .server import Runtime, ToolFailure, create_server


def _rt(args: argparse.Namespace) -> Runtime:
    return Runtime(args.home)


def cmd_seed(args: argparse.Namespace) -> int:
    rt = _rt(args)
    seed.build(rt.paths.db)
    querylog.write_log(rt.paths.query_log, querylog.build_synthetic_log(load_catalog()))
    print(f"warehouse: {rt.paths.db}\nquery log: {rt.paths.query_log}\n(all data is synthetic)")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    mcp, _ = create_server(args.home)
    if args.http:
        mcp.run("streamable-http")
    else:
        mcp.run()
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    rt = _rt(args)
    try:
        metrics = load_catalog(rt.paths.overlay)
    except CatalogError as e:
        print(f"catalog error: {e}", file=sys.stderr)
        return 1
    conn = sqlite3.connect(f"file:{rt.need_db().as_posix()}?mode=ro", uri=True)
    bad = 0
    for m in metrics.values():
        try:
            check_sql_compiles(conn, m)
            print(f"ok    {m.name} v{m.version}")
        except sqlite3.Error as e:
            bad += 1
            print(f"FAIL  {m.name}: {e}")
    for problem in governance.validate_against(conn, rt.gov):
        bad += 1
        print(f"FAIL  governance: {problem}")
    for name, cols in lineage.metric_columns(conn, metrics).items():
        for c in cols:
            if c in {f"{t}.{k}" for t, k in rt.gov.policy.deny}:
                bad += 1
                print(f"FAIL  {name} reads denied column {c}")
    return 1 if bad else 0


def cmd_lineage(args: argparse.Namespace) -> int:
    rt = _rt(args)
    conn = sqlite3.connect(f"file:{rt.need_db().as_posix()}?mode=ro", uri=True)
    names = [args.metric] if args.metric else sorted(rt.metrics)
    for n in names:
        if n not in rt.metrics:
            print(f"no metric named {n!r}", file=sys.stderr)
            return 1
        out = lineage.metric_lineage(conn, rt.metrics[n])
        print(f"{n} v{out['version']}  (owner: {rt.metrics[n].owner})")
        for t, cols in out["columns_by_table"].items():
            print(f"  {t}: {', '.join(cols)}")
    return 0


def cmd_impact(args: argparse.Namespace) -> int:
    rt = _rt(args)
    table, _, column = args.target.partition(".")
    try:
        sim = lineage.simulate_change(rt.need_db(), rt.metrics, table, column, args.change)
    except (LookupError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(sim, indent=2, default=str))
        return 0
    print(f"{sim['change']} on {sim['target']}: re-ran {sim['questions_checked']} golden questions on a throwaway copy")
    if not sim["metrics_affected"]:
        print("no metric changes or errors")
    for n, d in sim["detail"].items():
        ex = d["example"]
        counts = f"changed {d['changed']}/{d['questions']}  errors {d['errors']}/{d['questions']}"
        print(f"  {n:28s} {counts}  e.g. {ex['before']} -> {ex['after']}")
    print("unaffected: " + (", ".join(sim["unaffected_metrics"]) or "none"))
    return 0


def cmd_quality(args: argparse.Namespace) -> int:
    rt = _rt(args)
    res = quality.run_checks(rt.need_db(), rt.gov, args.table, metric_columns=rt.metric_columns())
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for r in res["results"]:
            extra = (
                f"  violations={r['violations']}  metrics at risk: {', '.join(r.get('metrics_at_risk', []))}"
                if r["status"] != "pass"
                else ""
            )
            print(f"{r['status']:5s} {r['id']}{extra}")
        print(f"\n{res['passing']}/{res['checked']} checks pass")
    return 1 if res["failing"] else 0


def cmd_govern(args: argparse.Namespace) -> int:
    rt = _rt(args)
    for r in sorted(rt.gov.policy.rules.values(), key=lambda r: r.dotted):
        print(f"{r.dotted:20s} {r.classification:13s} {r.policy:5s} {r.reason}")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    rt = _rt(args)
    base = load_catalog()  # packaged catalog only: sealed answers were computed under it
    log = querylog.read_log(rt.paths.query_log)
    result = golden.run_benchmark(
        rt.need_db(),
        base,
        lambda n: " ".join(e["sql"] for e in querylog.top_examples(log, n, 1)),
    )
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"questions                          {result['questions']}")
    print(f"search: right metric ranked first  {result['retrieval_top1']:.1%}")
    print(f"search: right metric in top 3      {result['retrieval_top3']:.1%}")
    print(f"catalog SQL matches sealed answer  {result['canonical_sql_correct']:.1%}")
    print(f"naive schema-only SQL matches      {result['naive_sql_correct']:.1%}  (hand-written strawman, see README)")
    print(f"context tokens, dump everything    ~{result['context_tokens_dump_everything_est']}  (estimate: chars/4)")
    print(f"context tokens, ladder (mean)      ~{result['context_tokens_ladder_mean_est']}  (estimate: chars/4)")
    print("\nper metric (canonical / naive correct out of n):")
    for name, v in result["per_metric"].items():
        print(f"  {name:28s} {v['canonical']}/{v['n']}   {v['naive']}/{v['n']}")
    return 0


def cmd_traces(args: argparse.Namespace) -> int:
    rt = _rt(args)
    records = traces.read_traces(rt.paths.traces)
    if not records:
        print("no traces yet")
        return 0
    for tool, s in traces.summarize(records).items():
        print(
            f"{tool:26s} calls={s['calls']:<4} errors={s['errors']:<3} "
            f"p50={s['p50_ms']}ms p95={s['p95_ms']}ms tokens~{s['response_tokens_est']}"
        )
    return 0


def cmd_proposals(args: argparse.Namespace) -> int:
    rt = _rt(args)
    items = proposals.list_proposals(rt.paths.proposals, args.status)
    if not items:
        print("no proposals")
    for p in items:
        print(f"{p['id']}  {p['status']:9s} {p['metric']:24s} {p['reason'][:70]}")
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    rt = _rt(args)
    try:
        p = proposals.get_proposal(rt.paths.proposals, args.id)
        m = rt.metric(p["metric"])
    except (proposals.ProposalError, Exception) as e:
        print(f"error: {getattr(e, 'message', e)}", file=sys.stderr)
        return 1
    print(json.dumps({k: v for k, v in p.items() if k != "evidence"}, indent=2))
    report = proposals.impact(rt.need_db(), m, p["new_sql"])
    print(f"\nimpact: {report['changed']} of {report['probes']} golden probes change")
    for r in report["rows"]:
        if r["changed"]:
            print(f"  {r['question']} {r['params']}: {r['current']} -> {r['proposed']}")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    rt = _rt(args)
    try:
        p = proposals.get_proposal(rt.paths.proposals, args.id)
        out = proposals.approve(
            rt.paths.proposals,
            rt.paths.overlay,
            rt.need_db(),
            rt.metric(p["metric"]),
            args.id,
            args.by,
            accept_diff=args.accept_diff,
            note=args.note,
        )
    except proposals.ProposalError as e:
        print(f"refused ({e.category}): {e.message}", file=sys.stderr)
        return 2
    changed, probes = out["impact"]["changed"], out["impact"]["probes"]
    print(f"approved: {out['metric']} is now v{out['new_version']} (answers changed on {changed}/{probes} probes)")
    return 0


def cmd_reject(args: argparse.Namespace) -> int:
    rt = _rt(args)
    try:
        proposals.reject(rt.paths.proposals, args.id, args.by, args.note)
    except proposals.ProposalError as e:
        print(f"refused ({e.category}): {e.message}", file=sys.stderr)
        return 2
    print(f"rejected {args.id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="footnote", description=__doc__)
    p.add_argument(
        "--home",
        type=Path,
        default=None,
        help="state directory (default ~/.footnote or $FOOTNOTE_HOME)",
    )
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed", help="build the synthetic demo warehouse and query log").set_defaults(fn=cmd_seed)
    s = sub.add_parser("serve", help="run the MCP server (stdio by default)")
    s.add_argument(
        "--http",
        action="store_true",
        help="serve over streamable HTTP instead of stdio",
    )
    s.set_defaults(fn=cmd_serve)
    sub.add_parser(
        "validate", help="check every metric compiles, governance matches the warehouse, no metric reads a denied column"
    ).set_defaults(fn=cmd_validate)
    lg = sub.add_parser("lineage", help="columns each metric reads (from the engine's own compiler)")
    lg.add_argument("metric", nargs="?")
    lg.set_defaults(fn=cmd_lineage)
    im = sub.add_parser("impact", help="what breaks if a column goes bad (simulated on a throwaway copy)")
    im.add_argument("target", help="table.column")
    im.add_argument("--change", choices=lineage.CHANGES, default="null_out")
    im.add_argument("--json", action="store_true")
    im.set_defaults(fn=cmd_impact)
    q = sub.add_parser("quality", help="run the declared data-quality checks")
    q.add_argument("--table")
    q.add_argument("--json", action="store_true")
    q.set_defaults(fn=cmd_quality)
    sub.add_parser("govern", help="list column classifications and policies").set_defaults(fn=cmd_govern)
    b = sub.add_parser("bench", help="run the 40-question golden benchmark")
    b.add_argument("--json", action="store_true")
    b.set_defaults(fn=cmd_bench)
    sub.add_parser("traces", help="summarize the local tool-call trace").set_defaults(fn=cmd_traces)
    ls = sub.add_parser("proposals", help="list proposed definition changes")
    ls.add_argument("--status", choices=["pending", "approved", "rejected"])
    ls.set_defaults(fn=cmd_proposals)
    sh = sub.add_parser("show", help="show a proposal and its impact on the golden probes")
    sh.add_argument("id")
    sh.set_defaults(fn=cmd_show)
    ap = sub.add_parser("approve", help="approve a proposal (humans only)")
    ap.add_argument("id")
    ap.add_argument("--by", required=True, help="your name, recorded in the audit trail")
    ap.add_argument(
        "--accept-diff",
        action="store_true",
        help="acknowledge that answers will change",
    )
    ap.add_argument("--note")
    ap.set_defaults(fn=cmd_approve)
    rj = sub.add_parser("reject", help="reject a proposal")
    rj.add_argument("id")
    rj.add_argument("--by", required=True)
    rj.add_argument("--note")
    rj.set_defaults(fn=cmd_reject)
    return p


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except ToolFailure as e:
        print(
            f"error ({e.category}): {e.message}" + (f"\nhint: {e.hint}" if e.hint else ""),
            file=sys.stderr,
        )
        return 1


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(argv))


if __name__ == "__main__":  # pragma: no cover
    main()
