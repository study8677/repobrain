"""Tests for living-knowledge CLI commands: log-pitfall, check-guardrails, and upgraded log-decision."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rb_cli import cli
from rb_cli.cli import app
from typer.testing import CliRunner

runner = CliRunner()


def _write_file(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_help_lists_living_knowledge_commands() -> None:
    """rb --help exposes log-pitfall, check-guardrails, and log-decision."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "log-pitfall" in result.output
    assert "check-guardrails" in result.output
    assert "log-decision" in result.output


def test_log_pitfall_first_hit_and_second_hit_auto_graduation(tmp_path: Path) -> None:
    """1st hit records active pitfall; 2nd hit merges and auto-graduates to guardrails.json."""
    _write_file(tmp_path / "src" / "runner.py", "import os\n\ndef run():\n    return os.system('echo hi')\n")

    first = runner.invoke(
        app,
        [
            "log-pitfall",
            "--title",
            "Avoid os.system",
            "--symptom",
            "Shell command broke on spaces with `os.system(`",
            "--rule",
            "Never call `os.system(`; use subprocess.run with an argument list.",
            "--root-cause",
            "Shell quoting bugs",
            "--scope",
            "src/runner.py,src",
            "--anchor",
            "src/runner.py:4",
            "--term",
            "subprocess,shell",
            "--expires-at",
            "2099-12-31",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert first.exit_code == 0, first.output
    assert "action: created" in first.output
    assert "status: active" in first.output
    assert "recurrence_count: 1" in first.output

    pitfalls_file = tmp_path / ".repobrain" / "pitfalls.jsonl"
    assert pitfalls_file.is_file()
    lines = pitfalls_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    first_record = json.loads(lines[0])
    assert first_record["status"] == "active"
    assert first_record["recurrence_count"] == 1
    assert first_record["scope"] == ["src/runner.py", "src"]
    assert first_record["terms"] == ["subprocess", "shell"]
    assert first_record["anchors"][0]["file"] == "src/runner.py"
    assert first_record["anchors"][0]["line"] == 4
    assert len(first_record["anchors"][0]["sha256"]) == 64

    second = runner.invoke(
        app,
        [
            "log-pitfall",
            "--title",
            "Avoid os.system",
            "--symptom",
            "Shell command broke on spaces with `os.system(`",
            "--prevention-rule",
            "Never call `os.system(`; use subprocess.run with an argument list.",
            "--scope",
            "src",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert second.exit_code == 0, second.output
    assert "action: merged" in second.output
    assert "status: graduated_to_guardrail" in second.output
    assert "recurrence_count: 2" in second.output
    assert "Graduated to guardrail" in second.output
    assert ".repobrain/guardrails.json" in second.output

    guardrails_payload = json.loads(
        (tmp_path / ".repobrain" / "guardrails.json").read_text(encoding="utf-8")
    )
    assert guardrails_payload["schema_version"] == 2
    assert len(guardrails_payload["guardrails"]) == 1
    assert guardrails_payload["guardrails"][0]["forbidden_regex"] == r"os\.system\("


def test_log_pitfall_json_output_and_explicit_guardrail(tmp_path: Path) -> None:
    """--json emits parseable JSON and explicit --forbidden-regex graduates immediately."""
    _write_file(tmp_path / "app" / "service.py", "def handle():\n    return eval('1+1')\n")

    result = runner.invoke(
        app,
        [
            "log-pitfall",
            "--id",
            "no-eval",
            "--title",
            "Disallow eval",
            "--symptom",
            "Arbitrary code execution",
            "--prevention-rule",
            "Never call eval on untrusted strings",
            "--forbidden-regex",
            r"\beval\(",
            "--scope-glob",
            "app/**/*.py",
            "--exclude-glob",
            "app/tests/**",
            "--anchor",
            "app/service.py:2",
            "--workspace",
            str(tmp_path),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["id"] == "no-eval"
    assert payload["status"] == "graduated_to_guardrail"
    assert payload["recurrence_count"] == 1
    assert payload["recording"]["action"] == "created"
    assert payload["recording"]["escalated"] is True
    assert payload["guardrail"]["forbidden_regex"] == r"\beval\("
    assert payload["guardrail"]["scope_glob"] == ["app/**/*.py"]
    assert payload["guardrail"]["exclude_glob"] == ["app/tests/**"]


def test_long_pitfall_id_keeps_strict_check_readable(tmp_path: Path) -> None:
    _write_file(tmp_path / "app.py", "x = 1\n")
    options = ["-w", str(tmp_path), "--json"]
    logged = runner.invoke(app, [
        "log-pitfall", "-t", "Retired API", "-s", "Bad result", "-r", "Use v2",
        "--id", "a" * 119, "--forbidden-regex", "old_api", "--scope-glob", "*.py", *options,
    ])
    assert logged.exit_code == 0, logged.output
    assert json.loads(logged.output)["status"] == "graduated_to_guardrail"
    checked = runner.invoke(app, ["check-guardrails", "--strict", *options])
    assert checked.exit_code == 0, checked.output
    assert json.loads(checked.output)["checked_guardrails"] == 1


def test_log_pitfall_validation_errors_and_home_expansion(tmp_path: Path, monkeypatch) -> None:
    """Empty inputs, bad anchors, and invalid expiry fail with exit 2; ~ expands."""
    for args in (
        ["--title", "  ", "--symptom", "x", "--rule", "y"],
        ["--title", "x", "--symptom", "\n\t", "--rule", "y"],
        ["--title", "x", "--symptom", "y", "--rule", "  "],
    ):
        res = runner.invoke(app, ["log-pitfall", *args, "--workspace", str(tmp_path)])
        assert res.exit_code == 2
        assert "empty or whitespace-only" in res.output.lower()
    assert not (tmp_path / ".repobrain").exists()

    missing_anchor = runner.invoke(
        app,
        [
            "log-pitfall",
            "--title",
            "Bad anchor",
            "--symptom",
            "Missing file",
            "--rule",
            "Do not guess paths",
            "--anchor",
            "does/not/exist.py",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert missing_anchor.exit_code == 2
    assert "does not exist" in missing_anchor.output.lower()

    traversal_anchor = runner.invoke(
        app,
        [
            "log-pitfall",
            "--title",
            "Escape anchor",
            "--symptom",
            "Path traversal",
            "--rule",
            "Stay inside workspace",
            "--anchor",
            "../outside.py",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert traversal_anchor.exit_code == 2
    assert "escapes the workspace" in traversal_anchor.output.lower()

    bad_expiry = runner.invoke(
        app,
        [
            "log-pitfall",
            "--title",
            "Bad expiry",
            "--symptom",
            "Bad date",
            "--rule",
            "Use ISO-8601",
            "--expires-at",
            "not-a-date",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert bad_expiry.exit_code == 2
    assert "expires_at" in bad_expiry.output.lower()

    fake_home = tmp_path / "fake_home"
    fake_cwd = tmp_path / "fake_cwd"
    (fake_home / "proj").mkdir(parents=True)
    fake_cwd.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(fake_cwd)

    expanded = runner.invoke(
        app,
        [
            "log-pitfall",
            "--title",
            "Home expanded pitfall",
            "--symptom",
            "Path tilde handling",
            "--rule",
            "Always expand ~ on workspace paths",
            "--workspace",
            "~/proj",
        ],
    )
    assert expanded.exit_code == 0, expanded.output
    assert (fake_home / "proj" / ".repobrain" / "pitfalls.jsonl").is_file()
    assert not (fake_cwd / "~").exists()


def test_check_guardrails_pass_fail_path_json_and_drift(tmp_path: Path) -> None:
    """check-guardrails returns exit 1 on violation, 0 on pass, supports --path, --no-drifted, --json."""
    bad_file = _write_file(
        tmp_path / "src" / "bad.py",
        "def bad():\n    return eval('2 + 2')\n",
    )
    _write_file(tmp_path / "src" / "good.py", "def good():\n    return 4\n")
    anchor_file = _write_file(tmp_path / "src" / "anchor.py", "# anchor v1\n")

    reg = runner.invoke(
        app,
        [
            "log-pitfall",
            "--id",
            "ban-eval",
            "--title",
            "No eval in src",
            "--symptom",
            "Unsafe eval usage",
            "--prevention-rule",
            "Never call `eval(` in src; parse safely instead.",
            "--forbidden-regex",
            r"\beval\(",
            "--scope-glob",
            "src/**/*.py",
            "--anchor",
            "src/anchor.py:1",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert reg.exit_code == 0, reg.output

    # FAIL on full workspace
    fail_res = runner.invoke(app, ["check-guardrails", "--workspace", str(tmp_path)])
    assert fail_res.exit_code == 1
    assert "FAIL" in fail_res.output
    assert "src/bad.py:2" in fail_res.output
    assert "eval('2 + 2')" in fail_res.output
    assert "Never call `eval(` in src" in fail_res.output

    # FAIL with --json
    fail_json = runner.invoke(
        app, ["check-guardrails", "--workspace", str(tmp_path), "--json"]
    )
    assert fail_json.exit_code == 1
    report = json.loads(fail_json.output)
    assert report["status"] == "FAIL"
    assert report["passed"] is False
    assert report["exit_code"] == 1
    assert len(report["violations"]) == 1
    assert report["violations"][0]["file"] == "src/bad.py"
    assert report["violations"][0]["line"] == 2

    # PASS when scoped to clean file via --path
    pass_scoped = runner.invoke(
        app,
        ["check-guardrails", "--workspace", str(tmp_path), "--path", "src/good.py"],
    )
    assert pass_scoped.exit_code == 0, pass_scoped.output
    assert "PASS" in pass_scoped.output

    # Drift anchor: default enforces with warning (exit 1); --no-drifted skips with warning (exit 0)
    anchor_file.write_text("# anchor v2 changed\n", encoding="utf-8")

    drifted_default = runner.invoke(
        app, ["check-guardrails", "--workspace", str(tmp_path)]
    )
    assert drifted_default.exit_code == 1
    assert "Warning:" in drifted_default.output
    assert "needs review" in drifted_default.output

    drifted_skipped = runner.invoke(
        app, ["check-guardrails", "--workspace", str(tmp_path), "--no-drifted", "--json"]
    )
    assert drifted_skipped.exit_code == 0, drifted_skipped.output
    skipped_payload = json.loads(drifted_skipped.output)
    assert skipped_payload["status"] == "no_executable_guardrails"
    assert skipped_payload["passed"] is False
    assert any("include_drifted=False" in w for w in skipped_payload["warnings"])

    # Fix violation -> PASS on whole workspace (even with --include-drifted)
    bad_file.write_text("def fixed():\n    return 4\n", encoding="utf-8")
    pass_fixed = runner.invoke(
        app, ["check-guardrails", "--workspace", str(tmp_path), "--include-drifted"]
    )
    assert pass_fixed.exit_code == 0, pass_fixed.output
    assert "PASS" in pass_fixed.output


@pytest.mark.parametrize("day", ["9999-12-30", "9999-12-31"])
def test_log_decision_last_calendar_days_json(tmp_path: Path, day: str) -> None:
    args = ["log-decision", "Keep API v1", "Compatibility", "--expires-at", day, "-w", str(tmp_path), "--json"]
    for options in (["--dry-run"], []):
        result = runner.invoke(app, [*args, *options])
        assert result.exit_code == 0, result.exception
        payload = json.loads(result.output)
        assert payload["expires_at"] == day and not payload["is_expired"]
        assert (tmp_path / ".repobrain/decisions.jsonl").exists() == (not options)


def test_upgraded_log_decision_writes_jsonl_and_log_md(tmp_path: Path) -> None:
    """rb log-decision populates structured decisions.jsonl AND keeps decisions/log.md compat."""
    _write_file(tmp_path / "engine" / "storage.py", "def atomic_write_text(p, t):\n    pass\n")

    res = runner.invoke(
        app,
        [
            "log-decision",
            "Use atomic writes for all persisted state",
            "Prevents partial JSON corruption on crash",
            "--title",
            "Atomic persistence",
            "--invariant",
            "Never write .repobrain files with raw open('w')",
            "--invariant",
            "Always route writes through atomic_write_text or atomic_write_json",
            "--scope",
            "engine/storage.py,engine",
            "--anchor",
            "engine/storage.py:1",
            "--expires-at",
            "2099-01-01",
            "--id",
            "atomic-writes",
            "--workspace",
            str(tmp_path),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["id"] == "atomic-writes"
    assert payload["title"] == "Atomic persistence"
    assert payload["invariants"] == [
        "Never write .repobrain files with raw open('w')",
        "Always route writes through atomic_write_text or atomic_write_json",
    ]
    assert payload["scope"] == ["engine/storage.py", "engine"]
    assert payload["anchors"][0]["file"] == "engine/storage.py"
    assert payload["anchors"][0]["line"] == 1
    assert payload["recording"]["action"] == "created"
    assert payload["recording"]["log_md"] == ".repobrain/decisions/log.md"

    # Both files exist and contain the decision
    jsonl_lines = (tmp_path / ".repobrain" / "decisions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(jsonl_lines) == 1
    stored = json.loads(jsonl_lines[0])
    assert stored["id"] == "atomic-writes"
    assert stored["invariants"] == payload["invariants"]

    log_md = (tmp_path / ".repobrain" / "decisions" / "log.md").read_text(encoding="utf-8")
    assert "**Decision:** Use atomic writes for all persisted state" in log_md
    assert "**Rationale:** Prevents partial JSON corruption on crash" in log_md

    # Updating the same --id updates decisions.jsonl without duplicating log.md
    upd = runner.invoke(
        app,
        [
            "log-decision",
            "Use atomic writes for all persisted state",
            "Updated rationale with cross-platform safety",
            "--id",
            "atomic-writes",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert upd.exit_code == 0, upd.output
    assert "action: updated" in upd.output
    log_md_after = (tmp_path / ".repobrain" / "decisions" / "log.md").read_text(encoding="utf-8")
    assert log_md_after == log_md


def test_missing_engine_fails_explicitly_without_silent_fallback(tmp_path: Path, monkeypatch) -> None:
    """When repobrain_engine is unavailable, all three commands fail with exit 1 and install hint."""
    def _missing():
        raise RuntimeError(f"RepoBrain engine is not installed. Install: {cli._INSTALL_ENGINE_HINT}")

    monkeypatch.setattr(cli, "_import_living_knowledge", _missing)

    for argv in (
        ["log-pitfall", "--title", "T", "--symptom", "S", "--rule", "R", "--workspace", str(tmp_path)],
        ["check-guardrails", "--workspace", str(tmp_path)],
        ["log-decision", "D", "R", "--workspace", str(tmp_path)],
    ):
        res = runner.invoke(app, argv)
        assert res.exit_code == 1
        assert "not installed" in res.output.lower()
        assert "pip install" in res.output.lower()

    assert not (tmp_path / ".repobrain").exists()
