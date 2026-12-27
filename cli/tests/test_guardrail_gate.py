"""Exercise the gate against a real Git index, including partial staging."""

import json
import sys

import pytest
from rb_cli.cli import app
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text
from typer.testing import CliRunner

runner = CliRunner()


def check(root, *args):
    return runner.invoke(app, ["check-guardrails", "-w", str(root), *args])


def git(root, *args):
    result = run_git(args, cwd=root)
    assert result.returncode == 0, result.stderr


def test_staged_bad_blob_clean_worktree_and_reverse(tmp_path):
    git(tmp_path, "init", "-q")
    name = "billing/refund credits 退款.py"
    source = tmp_path / name
    bad = "# Never call round()\ndef refund(x):\n    nearest = round\n    return nearest(x)\n"
    good = "# Never call round()\ndef refund(x):\n    return ratio_cents(x)\n"
    atomic_write_text(source, bad)
    git(tmp_path, "add", "--", name)
    log = ["log-pitfall", "-w", str(tmp_path), "-t", "Half cent", "-s", "Wrong refund",
           "-r", "Never call `round()` on billing amounts.", "--anchor", name]
    for _ in range(2):
        result = runner.invoke(app, log)
        assert result.exit_code == 0, result.output
    assert "ast_call" in result.output
    atomic_write_text(source, good)
    assert check(tmp_path).exit_code == 0
    atomic_write_text(tmp_path / "billing/untracked.py", "round(x)\n")
    result = check(tmp_path, "--staged", "--strict", "--no-drifted")
    assert result.exit_code == 1, result.output
    assert f"{name}:4" in result.output and "return nearest(x)" in result.output
    report = json.loads(check(tmp_path, "--staged", "--json").output)
    assert report["checked_files"] == 1
    assert report["violations"][0]["file"] == name and report["violations"][0]["line"] == 4

    git(tmp_path, "add", "--", name)
    atomic_write_text(source, bad)
    result = check(tmp_path, "--staged", "--path", "billing", "--json")
    assert result.exit_code == 0
    assert json.loads(result.output)["status"] == "PASS"
    source.unlink()
    result = check(tmp_path, "--staged", "--path", name, "--json")
    assert result.exit_code == 0 and json.loads(result.output)["checked_files"] == 1


def test_staged_rename_deletion_and_empty_index(tmp_path):
    git(tmp_path, "init", "-q")
    for name in ("old.py", "deleted.py", "unchanged.py"):
        atomic_write_text(tmp_path / name, "round(x)\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "fixture")
    atomic_write_json(tmp_path / ".repobrain/guardrails.json", {
        "schema_version": 2, "guardrails": [{"id": "money", "forbidden_regex": r"round\("}],
    })
    empty = check(tmp_path, "--staged", "--require-rules", "--json")
    assert empty.exit_code == 2
    assert json.loads(empty.output)["status"] == "uncovered_zero_files"
    relaxed = check(tmp_path, "--staged", "--json")
    assert relaxed.exit_code == 0 and not json.loads(relaxed.output)["passed"]
    git(tmp_path, "mv", "old.py", "new.py")
    git(tmp_path, "rm", "-q", "deleted.py")
    result = check(tmp_path, "--staged", "--json")
    assert result.exit_code == 1
    report = json.loads(result.output)
    assert report["checked_files"] == 1
    assert [v["file"] for v in report["violations"]] == ["new.py"]


@pytest.mark.parametrize("flag", ["--strict", "--require-rules"])
def test_zero_coverage_and_two_hit_prose(tmp_path, flag):
    def assert_no_rules():
        result = check(tmp_path)
        assert result.exit_code == 0 and "no_executable_guardrails" in result.output
        assert "PASS" not in result.output
        result = check(tmp_path, flag, "--json")
        assert result.exit_code == 2
        report = json.loads(result.output)
        assert report["status"] == "no_executable_guardrails" and not report["passed"]
        assert report["checked_guardrails"] == report["checked_files"] == 0

    assert_no_rules()
    assert not (tmp_path / ".repobrain").exists()
    log = ["log-pitfall", "-w", str(tmp_path), "-t", "Half cent", "-s", "Refund off by one",
           "-r", "Never round billing amounts with the built-in function."]
    assert runner.invoke(app, log).exit_code == 0
    result = runner.invoke(app, log)
    assert result.exit_code == 0 and "advisory_reminder" in result.output
    assert "no automated enforcement" in result.output
    assert "Graduated to guardrail" not in result.output
    assert_no_rules()
    assert "no automated enforcement" in check(tmp_path).output
    diagnostic = runner.invoke(app, ["diagnose", "-w", str(tmp_path), "--strict"])
    assert diagnostic.exit_code == 1 and "no automated enforcement" in diagnostic.output


def test_command_requires_explicit_opt_in(tmp_path):
    marker = tmp_path / "ran"
    command = [sys.executable, "-c", "open('ran','w').close(); raise SystemExit(7)"]
    atomic_write_json(tmp_path / ".repobrain/guardrails.json", {
        "schema_version": 2, "guardrails": [{"id": "tests", "matcher": "command", "command": command}],
    })
    skipped = check(tmp_path, "--strict", "--json")
    assert skipped.exit_code == 2 and not marker.exists()
    assert json.loads(skipped.output)["status"] == "coverage_gap"
    assert json.loads(skipped.output)["checked_guardrails"] == 0 and "--run-commands" in skipped.output
    git(tmp_path, "init", "-q")
    assert check(tmp_path, "--staged", "--run-commands").exit_code != 0
    assert not marker.exists()
    result = check(tmp_path, "--run-commands", "--json")
    assert result.exit_code == 1 and marker.is_file()
    report = json.loads(result.output)
    assert report["status"] == "FAIL" and report["checked_guardrails"] == 1
    assert report["violations"][0]["guardrail_id"] == "tests"
    assert "status 7" in report["violations"][0]["snippet"]


def test_staged_anchor_cannot_be_redirected_by_worktree_symlink(tmp_path):
    git(tmp_path, "init", "-q")
    source = tmp_path / "refund.py"
    atomic_write_text(source, "round(x)\n")
    git(tmp_path, "add", source.name)
    result = runner.invoke(app, [
        "log-pitfall", "-w", str(tmp_path), "-t", "Refund", "-s", "Off by one", "-r", "Never round",
        "--forbidden-regex", r"round\(", "--anchor", source.name,
    ])
    assert result.exit_code == 0
    source.unlink()
    atomic_write_text(tmp_path / "safe.py", "safe(x)\n")
    try:
        source.symlink_to("safe.py")
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    result = check(tmp_path, "--staged", "--no-drifted", "--json")
    assert result.exit_code == 1
    assert json.loads(result.output)["violations"][0]["file"] == "refund.py"


def test_staged_git_error_never_scans_working_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    atomic_write_json(tmp_path / ".repobrain/guardrails.json", {
        "schema_version": 2, "guardrails": [{"id": "money", "forbidden_regex": "bad"}],
    })
    atomic_write_text(tmp_path / "app.py", "good()")
    result = check(tmp_path, "--staged", "--json")
    assert result.exit_code != 0
    assert "git diff failed" in json.loads(result.output)["error"]


def test_six_files_show_actual_call_backend_and_full_coverage(tmp_path):
    files = {
        "app.js": "Math.round(x)", "view.ts": "Math.round\n(x)", "lib.go": "cost := round(x)",
        "calc.rs": "let cost = round(x);", "string.ts": 'const s = "round(x)";', "comment.rs": "// round(x)",
    }
    for path, content in files.items():
        atomic_write_text(tmp_path / path, content)
    atomic_write_json(tmp_path / ".repobrain/guardrails.json", {
        "schema_version": 2, "guardrails": [{"id": "money", "matcher": "ast_call", "forbidden_calls": ["round"]}],
    })
    result = check(tmp_path, "--require-rules", "--json")
    report = json.loads(result.output)
    assert result.exit_code == 1 and report["checked_files"] == 6
    assert [(v["file"], v["line"], v["actual_backend"]) for v in report["violations"]] == [
        (path, 1, "universal_lexer") for path in ("app.js", "calc.rs", "lib.go", "view.ts")
    ]
    record, = report["rule_coverage"]
    assert record["configured_matcher"] == "ast_call" and record["actual_backends_used"] == ["universal_lexer"]
    assert record["evaluated_files_count"] == record["applicable_files_count"] == 6
    assert not report["coverage_summary"]["has_coverage_gaps"]
    text = check(tmp_path, "--strict").output
    assert "actual backend(s): universal_lexer" in text and "6/6" in text


@pytest.mark.parametrize("matcher,status", [
    ({"matcher": "missing"}, "unsupported_matcher"),
    ({"matcher": "ast_call", "forbidden_calls": ["round"], "scope_glob": ["*.rs"]}, "uncovered_zero_files"),
    ({"matcher": "ast_call", "forbidden_calls": ["round"], "scope_glob": ["*.py"]}, "evaluation_error"),
    ({"forbidden_regex": "missing"}, "partial_coverage"),
])
def test_clean_rule_cannot_mask_unverifiable_sibling(tmp_path, matcher, status):
    atomic_write_text(tmp_path / "ok.js", "safe(x)")
    atomic_write_text(tmp_path / "bad.py", "invalid(")
    (tmp_path / "blob").write_bytes(b"\x00")
    atomic_write_json(tmp_path / ".repobrain/guardrails.json", {
        "schema_version": 2, "guardrails": [
            {"id": "clean", "forbidden_regex": "missing", "scope_glob": ["*.js"]}, {"id": "other", **matcher},
        ],
    })
    result = check(tmp_path, "--strict", "--json")
    report = json.loads(result.output)
    assert result.exit_code == 2 and report["status"] == "coverage_gap" and not report["passed"]
    assert report["coverage_summary"]["covered_rules"] == 1
    assert [record["status"] for record in report["rule_coverage"]] == ["covered", status]
    assert "other" in report["coverage_summary"]["blocking_reason"]
