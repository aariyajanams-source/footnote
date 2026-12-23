from footnote import catalog, golden


def test_stemmer_joins_word_forms():
    assert catalog.stem("churned") == catalog.stem("churn")
    assert catalog.stem("cancelled") == catalog.stem("cancellations")
    assert catalog.stem("process") == "process"  # double-s words are left alone
    assert catalog.stem("2026") == "2026"


def test_exact_metric_name_beats_longer_names(metrics):
    idx = catalog.MetricIndex(metrics)
    assert idx.search("what is our MRR")[0][0] == "mrr"
    assert idx.search("MRR churn")[0][0] == "churned_mrr"


def test_no_hits_for_nonsense(metrics):
    assert catalog.MetricIndex(metrics).search("zzzz qqqq") == []


def test_golden_questions_retrieval_floor(metrics):
    idx = catalog.MetricIndex(metrics)
    qs = golden.load_golden()["questions"]
    top1 = sum(idx.search(q["question"], 3)[0][0] == q["metric"] for q in qs)
    top3 = sum(q["metric"] in [n for n, _ in idx.search(q["question"], 3)] for q in qs)
    assert top3 == len(qs)
    assert top1 / len(qs) >= 0.85


def test_exact_metric_name_survives_a_large_catalog_of_near_misses(metrics):
    """Regression for v0.2: at 1000 metrics, BM25 alone ranked 'mrr_by_region' etc. above 'mrr' for 'What was our MRR?'."""
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "eval"))
    from footnote.catalog import MetricIndex
    from scale_eval import catalog_of

    idx = MetricIndex(catalog_of(1000, metrics))
    assert idx.search("What was our MRR on 2026-06-30?", 1)[0][0] == "mrr"


def test_dates_and_years_do_not_affect_ranking(metrics):
    from footnote.catalog import MetricIndex

    idx = MetricIndex(metrics)
    assert idx.search("win rate 2026-01-01 to 2026-03-31", 3) == idx.search("win rate", 3)
    assert idx.search("win rate in 2025", 3) == idx.search("win rate", 3)


def test_heldout_questions_stay_in_top3(metrics):
    from pathlib import Path

    import yaml

    from footnote.catalog import MetricIndex

    qs = yaml.safe_load((Path(__file__).resolve().parent.parent / "eval" / "heldout_questions.yaml").read_text())
    idx = MetricIndex(metrics)
    assert sum(q["metric"] in [n for n, _ in idx.search(q["question"], 3)] for q in qs) == len(qs) == 24
