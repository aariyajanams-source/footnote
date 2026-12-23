# Design notes

## Why a ladder instead of one big tool

The context an agent needs per question is small: one metric, its rules, maybe one past query. Returning the whole catalog on every call spends tokens on metrics that are irrelevant and makes the relevant rule harder to find. The ladder (search, definition, run, examples, raw SQL) lets the agent stop early. `footnote bench` compares the two on the demo catalog (about 591 vs 2,116 tokens per question, a characters/4 estimate), and with only eight metrics that gap understates how the two scale.

## Why rules live next to the SQL

The catalog stores the business rules as prose *and* the SQL that implements them. The prose is what a person or an agent reads to decide whether the metric fits the question; the SQL is what runs. Keeping them in one record makes a stale definition visible: when someone changes the rule they see the SQL beside it.

## Why `run_metric` exists alongside `run_query`

If the agent rewrites SQL for a question the catalog already answers, every rewrite is a chance to drop a rule. `run_metric` removes the rewrite: validated parameters in, vetted SQL out, with the rules returned alongside the value so the agent can state them. `run_query` stays for questions no metric covers.

## Read-only, in the engine

A string filter for "no writes" is easy to bypass (comments, CTEs that end in DELETE, `PRAGMA writable_schema`). The guard layers the database file opened read-only, a SQLite authorizer that allows only SELECT/READ/FUNCTION/RECURSIVE actions, a single statement, a progress-handler timeout and a row cap. The first check (`SELECT` or `WITH` prefix) exists only to give a friendly error; the engine is the control. On a real warehouse this layer becomes a read-only database role.

## Staleness detection, and its limits

Signal: a predicate that most recent analyst queries for a metric share, and the canonical SQL lacks. It is computed over the top-level conjuncts of the main WHERE clause, with `BETWEEN ... AND ...` kept together and subqueries treated as one conjunct.

What it cannot see: rule changes that are not plain predicates (a changed join, a new CASE branch), history that inlines literals so the same filter looks different each time, and a rule that was *removed* (the reverse case is not implemented). It needs at least three recent queries and a share of at least half, so one analyst's odd query is not drift (tested). The output is evidence plus the effect on the golden probes. It never edits anything.

## The approval gate

An agent can write a proposal; only the CLI can approve, and approval requires a name. Before approving, the new SQL is run beside the old over the golden parameter sets for that metric:

- if the new SQL fails on any probe, approval is refused;
- if any answer changes, approval is refused until the approver passes `--accept-diff`, so a changed number is always a conscious decision;
- a proposal written against version N cannot be applied once the metric is at N+1.

Approval appends a version to an overlay file (`version`, SQL, proposer reason, approver, timestamp, how many probes changed) and the server reloads when the file's modification time changes. History is kept in the metric record. This gives an audit trail without a database.

A weakness to be honest about: the impact report covers only the five golden parameter sets per metric, so a change that matters on other inputs can pass.

## Why the benchmark has no model in it

It isolates what this server controls: is the right metric found, is its SQL correct, how much context does it cost. Adding a model adds noise from prompting and sampling that this repo cannot control or reproduce offline. The cost is that it says nothing about end-to-end accuracy; that needs a model adapter and repeated runs, and is listed as not done.

## Trace privacy

Traces are for debugging and cost accounting, so they hold counts, latencies and estimated tokens, but never SQL or parameters, which can contain business-sensitive literals. Nothing is sent anywhere.

## Column policy in the engine (v0.2)

A policy that lives in a SQL parser or regex is a policy that can be spelled around: aliases, `SELECT *`, sub-queries, CTEs, `json_group_array`. SQLite reports every column the statement will read to the authorizer, after name resolution, so the policy attaches there. `deny` returns `SQLITE_DENY`, the statement fails to prepare and the guard maps it to `PolicyViolation`, naming the column. `mask` returns `SQLITE_IGNORE`, which makes the column read as NULL, so aggregates on other columns keep working and a filter on the masked column sees nothing. The cost of masking is that a caller who ignores the `masked_columns` field can mistake NULL for missing data, which is why the result carries a warning. What it does not stop: inference through allowed columns (two counts that differ by one row), and anything that happens outside this server.

## Lineage is a superset, and it is checked

`lineage.columns_read` prepares `EXPLAIN <sql>` with a recording authorizer: the columns the engine reads, anywhere in the statement. That is a superset of "columns that can change the answer" and says nothing about how an output is derived. The property that matters is soundness (lineage never misses a dependency), and it is tested exhaustively on the demo: for every column, break it on an in-memory copy and re-run all 40 golden questions; any metric that changes must be in the lineage set. Precision is reported separately against the same 40 questions.

`simulate_change` backs `impact_of_change`. It copies the warehouse with the SQLite backup API into memory, applies one of `null_out`, `drop_column`, `rename_column`, and compares golden answers before and after. Primary keys cannot be nulled in SQLite, so they are simulated by rename.

## Quality checks and the metrics they endanger

Declared expectations compile to a count of violating rows and run read-only. Each carries the columns it reads, so a failing check can name the metrics at risk by intersecting with lineage. The report only knows what was declared: the incident demo nulls a column nobody wrote a check for, and the report does not see it. An unknown column in a declared check is an `error`, not a pass, because SQLite quietly reads an unknown double-quoted identifier as a string.

## Ranking at catalog scale, and two cheap hot paths (v0.2)

With hundreds of metrics, the IDF of a word like "mrr" grows, and so do the BM25 scores of short distractor metrics that repeat it. A constant boost for an exact name match stops being enough, so the boost is now proportional to the summed IDF of the phrase. Document length ignores the rules prose, because a long, carefully documented metric is not less relevant. ISO dates and years are removed from queries before ranking, but other numbers are kept, because "30 days" and "P1" carry meaning. `eval/scale_eval.py` measures all of this against a held-out question set frozen before the change.

Two hot paths were measured and fixed. `get_metric` used to re-parse `golden.yaml` (pure-Python YAML, about 54 ms) and re-run every data-quality check on each call, about 17 ms in total. The golden set is now parsed once per process, and quality results are cached under a stamp built from the warehouse file, its `-wal` file and the overlay, so a committed write invalidates the cache even before a WAL checkpoint (tested). The call now takes about 1.6 ms.
