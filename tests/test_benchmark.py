import sqlite3

from footnote import golden, querylog, seed


def test_sealed_answers_match_a_fresh_recomputation(tmp_path):
    """The stored answers must be exactly what the reference SQL gives on the seeded warehouse."""
    g = golden.load_golden()
    db = seed.build(tmp_path / "w.db", seed=g["seed"])
    conn = sqlite3.connect(db)
    for q in g["questions"]:
        got = conn.execute(
            g["reference_sql"][q["metric"]],
            {**{k: None for k in ("segment",)}, **q["params"]},
        ).fetchone()[0]
        assert golden.grade(got, q["answer"]), q["id"]


def test_grade_rules():
    assert golden.grade(3, 3) and not golden.grade(3, 4)
    assert golden.grade(10.004, 10.0) and not golden.grade(10.2, 10.0)
    assert golden.grade(None, None) and not golden.grade(None, 0)


def test_benchmark_headlines(base_home, metrics):
    log = querylog.read_log(base_home / "query_log.jsonl")
    r = golden.run_benchmark(
        base_home / "warehouse.db",
        metrics,
        lambda n: " ".join(e["sql"] for e in querylog.top_examples(log, n, 1)),
    )
    assert r["questions"] == 40
    assert r["canonical_sql_correct"] == 1.0
    assert r["retrieval_top3"] == 1.0 and r["retrieval_top1"] >= 0.85
    assert r["naive_sql_correct"] < 0.3  # the point of the exercise: undocumented rules change answers
    assert r["context_tokens_ladder_mean_est"] < r["context_tokens_dump_everything_est"]


def test_every_golden_metric_has_naive_and_reference_sql():
    g = golden.load_golden()
    assert set(g["naive_sql"]) == set(g["reference_sql"])
    assert {q["metric"] for q in g["questions"]} == set(g["reference_sql"])
    assert all(q["answer"] is not None for q in g["questions"])
