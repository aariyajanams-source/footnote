import json

import pytest

from footnote.cli import run


def test_seed_validate_bench_roundtrip(tmp_path, capsys):
    assert run(["--home", str(tmp_path), "seed"]) == 0
    assert run(["--home", str(tmp_path), "validate"]) == 0
    assert "ok    mrr v1" in capsys.readouterr().out
    assert run(["--home", str(tmp_path), "bench"]) == 0
    out = capsys.readouterr().out
    assert "catalog SQL matches sealed answer  100.0%" in out
    assert run(["--home", str(tmp_path), "bench", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["questions"] == 40 and data["canonical_sql_correct"] == 1.0


def test_traces_command_on_empty_and_after_use(home, capsys):
    assert run(["--home", str(home), "traces"]) == 0
    assert "no traces yet" in capsys.readouterr().out


def test_proposal_commands(home, capsys):
    assert run(["--home", str(home), "proposals"]) == 0
    assert "no proposals" in capsys.readouterr().out
    assert run(["--home", str(home), "show", "p999"]) == 1
    assert run(["--home", str(home), "approve", "p999", "--by", "me"]) == 2
    assert run(["--home", str(home), "reject", "p999", "--by", "me"]) == 2


def test_approval_requires_a_name():
    with pytest.raises(SystemExit):
        run(["approve", "p001"])  # --by is required: approval is attributable


def test_missing_warehouse_is_reported(tmp_path, capsys):
    assert run(["--home", str(tmp_path), "validate"]) == 1
    err = capsys.readouterr().err
    assert "warehouse not found" in err and "footnote seed" in err


def test_lineage_impact_quality_govern_commands(home, capsys):
    from footnote.cli import run

    assert run(["--home", str(home), "lineage", "mrr"]) == 0
    assert "subscriptions" in capsys.readouterr().out
    assert run(["--home", str(home), "impact", "subscriptions.ended_at"]) == 0
    assert "mrr" in capsys.readouterr().out
    assert run(["--home", str(home), "impact", "deals.nope"]) == 1
    assert run(["--home", str(home), "quality"]) == 0
    assert "checks pass" in capsys.readouterr().out
    assert run(["--home", str(home), "govern"]) == 0
    assert "contacts.email" in capsys.readouterr().out
    assert run(["--home", str(home), "validate"]) == 0
