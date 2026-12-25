"""Offline checks of the held-out task and scoring protocol."""

from __future__ import annotations

import json
import sys

import pytest

from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text

import benchmark as bench


def solution(case):
    edits, refs = [], []
    for row in bench.checks(case):
        ref = {"path": row["path"], "line": row["line"]}
        edits.append({**ref, "value": row["after"]})
        refs.append(ref)
    return {"edits": edits, "evidence": refs}


def test_prepare_is_blind_and_reproducible(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    bench.prepare(first)
    bench.prepare(second)
    with pytest.raises(FileExistsError):
        bench.prepare(first)
    for case, sources in bench.SOURCES.items():
        root = first / case
        files = [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]
        assert {p.relative_to(root).as_posix() for p in files} == {
            *sources,
            ".repobrain/project.json",
        }
        for path, source in sources.items():
            checkout = (root / path).parent
            assert (root / path).read_text(encoding="utf-8") == source
            assert run_git(["status", "--porcelain"], cwd=checkout).stdout == ""
            a = run_git(["rev-parse", "HEAD"], cwd=checkout)
            b = run_git(["rev-parse", "HEAD"], cwd=second / case / checkout.name)
            assert a.returncode == b.returncode == 0 and a.stdout == b.stdout
        baseline = bench.prompt(case)
        assert bench.task(case) in baseline
        assert all(path in baseline for path in sources)
        assert "checks.json" not in baseline
        assert all(
            str(item["after"]) not in baseline
            for item in bench.checks(case)
            if str(item["after"]) not in bench.task(case)
        )


@pytest.mark.parametrize("case", ["single", "multi"])
def test_hidden_checks_reject_incomplete_and_incorrect_patches(case):
    answer = solution(case)
    assert bench.grade(case, answer)["passed"]
    answer["edits"].pop()
    incomplete = bench.grade(case, answer)
    assert not incomplete["passed"] and incomplete["missing_edits"] == 1
    assert incomplete["missing_repos"] == (case == "multi")
    answer = solution(case)
    answer["edits"][0]["value"] = 123 if case == "single" else "other.topic"
    wrong = bench.grade(case, answer)
    assert not wrong["passed"] and wrong["wrong_values"] == 1


@pytest.mark.parametrize(
    "case,path,line,value",
    [
        ("single", "pickup/holds.py", 5, 259200),
        ("multi", "catalog/consumer.py", 10, "stocktake.closed.v3"),
        ("multi", "replay/consumer.py", 2, "stocktake.closed.v3"),
    ],
)
def test_extra_edits_to_exceptions_fail(case, path, line, value):
    answer = solution(case)
    extra = {"path": path, "line": line}
    answer["edits"].append({**extra, "value": value})
    answer["evidence"].append(extra)
    result = bench.grade(case, answer)
    assert not result["passed"]
    assert result["extra_edits"] == 1
    assert result["extra_repos"] == int(path.startswith("replay"))


def test_no_code_or_arbitrary_paths_and_no_unsupported_citations():
    for field, obj in [
        ("path", "../hidden.py"),
        ("line", True),
        ("line", -1),
        ("value", "f()"),
        ("value", 1),
        ("value", []),
    ]:
        answer = solution("multi")
        answer["edits"][0][field] = obj
        assert bench.grade("multi", answer)["status"] == "invalid_output"
    answer = solution("multi")
    answer["evidence"][0]["path"] = "bogus/not-found.py"
    changed = bench.grade("multi", answer)
    assert not changed["passed"]
    assert changed["unsupported_refs"] == changed["uncited_edits"] == 1
    answer = solution("multi")
    answer["edits"] *= 2
    assert bench.grade("multi", answer)["status"] == "invalid_output"


def test_prompts_share_one_source_view_and_redact_diagnostics():
    base = bench.prompt("single")
    static = bench.prompt("single", "context")
    enhanced = bench.prompt("single", "context", "finding")
    assert static.startswith(base) and enhanced.startswith(static)
    assert "finding" not in static and "finding" in enhanced
    assert "sample-value" not in bench.prompt("single", "Authorization: Bearer sample-value")
    with pytest.raises(ValueError, match="Deep"):
        bench.prompt("single", deep="finding")
    with pytest.raises(ValueError, match="Empty"):
        bench.prompt("multi", " ")


def test_invalid_record_cannot_abort_or_improve_score(tmp_path):
    atomic_write_text(tmp_path / "single/static.json", '{"response":')
    atomic_write_json(tmp_path / "multi/static.json", [])
    report = bench.report(tmp_path)
    assert report["arms"]["static"] == {"passed": 0, "planned": 2, "missing": 0}
    assert all(r["status"] == "invalid_output" for r in report["rows"] if r["arm"] == "static")
    atomic_write_json(
        tmp_path / "multi/static.json",
        {
            "response": solution("multi"),
            "metrics": {"agent_ms": "unknown", "build_ms": 0, "query_ms": 5},
        },
    )
    with pytest.raises(ValueError, match="measurements"):
        bench.report(tmp_path)


def test_cli_scores_only_json_answers_and_exits_nonzero_on_failure(tmp_path, monkeypatch, capsys):
    answer = tmp_path / "answer.json"
    monkeypatch.setattr("sys.argv", ["benchmark.py", "grade", "multi", str(answer)])
    atomic_write_text(answer, "invalid model output")
    with pytest.raises(SystemExit) as stopped:
        bench.main()
    assert stopped.value.code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "invalid_output"
    atomic_write_json(answer, solution("multi"))
    bench.main()
    assert json.loads(capsys.readouterr().out)["passed"] is True


def test_report_counts_missing_and_failed_attempts_and_preserves_unknowns(tmp_path):
    atomic_write_json(
        tmp_path / "single/native.json",
        {
            "response": solution("single"),
            "metrics": {"build_tokens": 0, "query_tokens": 0, "agent_tokens": 130},
        },
    )
    atomic_write_json(tmp_path / "multi/native.json", {"error": "timeout"})
    atomic_write_json(tmp_path / "multi/static.json", {"response": "not a patch"})
    result = bench.report(tmp_path)
    assert result["arms"]["native"]["passed"] == 1
    assert result["arms"]["native"]["planned"] == 2
    rows = {(r["case"], r["arm"]): r for r in result["rows"]}
    assert len(rows) == 10
    assert rows["single", "native"]["metrics"]["total_tokens"] == 130
    assert rows["multi", "native"]["status"] == "timeout"
    assert rows["multi", "static"]["status"] == "invalid_output"
    assert rows["single", "ai"]["status"] == "missing"
    assert rows["single", "ai"]["metrics"]["total_tokens"] is None


def test_report_rejects_nonexistent_results_path_and_allows_empty_dir(
    tmp_path, monkeypatch, capsys
):
    missing = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError, match=r"does-not-exist"):
        bench.report(missing)

    monkeypatch.setattr(sys, "argv", ["benchmark.py", "report", str(missing)])
    with pytest.raises(SystemExit) as stopped:
        bench.main()
    assert stopped.value.code == 1
    assert "does-not-exist" in capsys.readouterr().err

    empty = tmp_path / "empty"
    empty.mkdir()
    result = bench.report(empty)
    assert len(result["rows"]) == 10
    assert all(row["status"] == "missing" for row in result["rows"])


@pytest.mark.parametrize(
    "archive,key",
    [
        ({"singel": {"static": {"error": "timeout"}}}, "singel"),
        ({"single": {"statci": {"error": "timeout"}}}, "statci"),
    ],
)
def test_report_rejects_unknown_archive_case_and_arm_keys(tmp_path, archive, key):
    path = tmp_path / "results.json"
    atomic_write_json(path, archive)
    with pytest.raises(ValueError, match=key):
        bench.report(path)


def test_report_accepts_partial_archive_and_keeps_missing_rows(tmp_path):
    path = tmp_path / "results.json"
    atomic_write_json(path, {"single": {"static": {"error": "timeout"}}})
    result = bench.report(path)
    rows = {(r["case"], r["arm"]): r for r in result["rows"]}
    assert len(rows) == 10
    assert rows["single", "static"]["status"] == "timeout"
    assert sum(row["status"] == "missing" for row in result["rows"]) == 9
    assert result["arms"]["static"] == {"passed": 0, "planned": 2, "missing": 1}


@pytest.mark.parametrize("run", ["pilot", "reviewed"])
def test_checked_in_trial_can_be_rescored_without_a_provider(run):
    result = bench.report(bench.HERE / "results" / f"{run}.json")
    assert len(result["rows"]) == 10
    assert all(row["status"] == "passed" for row in result["rows"])
    assert all(row["metrics"]["agent_tokens"] > 0 for row in result["rows"])
