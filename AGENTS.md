# AGENTS.md

Operating notes for coding agents (and people) working on this repository.

## Commands

```bash
uv venv && uv pip install -e ".[dev]"        # or: python -m venv .venv && pip install -e ".[dev]"
ruff check . && ruff format --check .
pytest                                          # 120 tests, about 17 seconds
footnote seed && footnote bench     # demo warehouse + 40-question benchmark
python examples/demo_session.py                 # scripted end-to-end loop
python examples/incident_demo.py                # data incident, lineage, governance
python eval/governance_eval.py                  # policy attacks + lineage soundness (writes docs/governance-output.txt)
python eval/scale_eval.py                       # search + context cost at 8..3000 metrics (writes docs/scale-output.txt)
python eval/build_golden.py                     # regenerate golden.yaml (see "Golden file")
```

Python 3.11 or newer. The MCP SDK is v2 (`from mcp.server.mcpserver import MCPServer`; v1's `FastMCP` no longer exists).

## Invariants. Do not break these

1. **No approve, apply, reject or delete tool on the MCP server.** An agent proposes; a person approves through the CLI. `test_tool_surface` fails if a tool name contains one of those words.
2. **Agent-supplied SQL only runs through `sqlguard.run_readonly`.** It relies on the read-only file URI and the SQLite authorizer, not on string checks. Never execute agent SQL on another connection.
3. **Traces never contain SQL text, parameter values or result rows**, only tool, status, latency, estimated tokens, error category, catalog version and an argument hash. `test_traces_record_calls_but_never_sql_or_parameters` guards this. No telemetry leaves the machine.
4. **Tools return structured errors** (`{"ok": false, "error": {category, message, hint}}`) for anything an agent can fix. Reserve exceptions for bugs; the trace wrapper turns those into `InternalError`.
5. **Every number in the README must be reproducible with a command in this repo.** If you change behaviour, re-run `footnote bench` and the tests and update the README. Do not write a figure you did not just measure.
6. **Governed columns are enforced by the engine, never by SQL text.** `run_query` and `run_metric` must always pass `policy=` to `sqlguard.run_readonly`. Do not add a regex or parser check as a substitute. Governed sample values never appear in `describe_table`.
7. **Predicate text keeps its original case** in suggestions (`freshness.conjunct_pairs`). SQLite compares strings case-sensitively, and an earlier version lower-cased `'Partner'` and silently changed the filter.
8. **Lineage must stay sound**: `test_lineage_is_sound_for_every_column` fails if any metric's answer changes when a column it does not read is broken. A quality check that names a missing column must report `error`, never `pass` (SQLite treats an unknown "quoted" name as a string literal).

## Held-out search questions

`eval/heldout_questions.yaml` was frozen before v0.2 touched ranking. Never edit it to raise a score; add a new file instead, and report before/after for any ranking change on both question sets.

## Golden file

`src/footnote/data/golden.yaml` is generated. Sealed answers come from the reference SQL in `eval/build_golden.py`, which is deliberately formulated differently from the catalog SQL. Change the seed, the schema or the reference SQL, then run `python eval/build_golden.py` and **review the diff**: an answer that moves is either a bug or a deliberate change that needs saying in the commit message. Never edit sealed answers by hand to make a test pass.

## Adding a metric

1. Add it to `data/metrics.yaml` with `params` that exactly match the `:placeholders` in the SQL, at least one entry in `rules`, and a `description` and `aliases` a person would search for.
2. Add its reference SQL and naive SQL and five question variants in `eval/build_golden.py`; rebuild the golden file.
3. `footnote validate` and `pytest`. A paraphrase that search misses is a finding to report, not something to hide by stuffing aliases.

## Conventions

- Small modules with one job; the table in the README maps each file to its responsibility.
- Dates are `YYYY-MM-DD` strings; money is a REAL rounded to 2 decimals in the demo data.
- Tests use the `home` fixture (fresh seeded state) when they write, and `base_home` (shared, read-only) when they do not.
- Be explicit about what is verified and what is inferred when writing docs or commit messages.
