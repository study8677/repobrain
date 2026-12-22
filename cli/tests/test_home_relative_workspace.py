"""Tests for home-relative workspace expansion in report, log-decision and clean commands."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from rb_cli.cli import app

runner = CliRunner()


def test_report_expands_home_and_preserves_existing_unicode_entries(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    fake_home.mkdir(exist_ok=True)
    fake_cwd.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(fake_cwd)

    existing_file = fake_home / "demo" / ".repobrain" / "memory" / "reports.md"
    existing_file.parent.mkdir(parents=True)
    existing_file.write_text("# Existing\n\nPoprzedni wpis 中文\n", encoding="utf-8")

    result = runner.invoke(app, ["report", "Nowy raport zażółć", "--workspace", "~/demo"])
    assert result.exit_code == 0, result.output
    assert not (fake_cwd / "~").exists()
    content = existing_file.read_text(encoding="utf-8")
    assert "Poprzedni wpis 中文" in content
    assert "Nowy raport zażółć" in content

    # Relative path still resolves against cwd
    rel_result = runner.invoke(app, ["report", "Relative entry", "--workspace", "rel-proj"])
    assert rel_result.exit_code == 0, rel_result.output
    assert (fake_cwd / "rel-proj" / ".repobrain" / "memory" / "reports.md").exists()

    # Absolute path is preserved
    abs_dir = tmp_path / "abs-proj"
    abs_result = runner.invoke(app, ["report", "Absolute entry", "--workspace", str(abs_dir)])
    assert abs_result.exit_code == 0, abs_result.output
    assert (abs_dir / ".repobrain" / "memory" / "reports.md").exists()


def test_log_decision_expands_home_and_preserves_existing_unicode_entries(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    fake_home.mkdir(exist_ok=True)
    fake_cwd.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(fake_cwd)

    existing_file = fake_home / "demo" / ".repobrain" / "decisions" / "log.md"
    existing_file.parent.mkdir(parents=True)
    existing_file.write_text("# Decisions\n\nPoprzednia decyzja 中文\n", encoding="utf-8")

    result = runner.invoke(
        app,
        ["log-decision", "Use SQLite", "Prostszy deployment zażółć", "--workspace", "~/demo"],
    )
    assert result.exit_code == 0, result.output
    assert not (fake_cwd / "~").exists()
    content = existing_file.read_text(encoding="utf-8")
    assert "Poprzednia decyzja 中文" in content
    assert "**Decision:** Use SQLite" in content
    assert "**Rationale:** Prostszy deployment zażółć" in content


@pytest.mark.parametrize("target", ["home", "relative", "absolute"])
def test_clean_removes_logs_only_from_the_requested_workspace(
    tmp_path: Path, monkeypatch, target: str
) -> None:
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    fake_home.mkdir(exist_ok=True)
    fake_cwd.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(fake_cwd)

    absolute = tmp_path / "abs-proj"
    arguments = {"home": "~/demo", "relative": "rel-proj", "absolute": str(absolute)}
    logs = {
        "home": fake_home / "demo" / "artifacts" / "logs" / "run.log",
        "relative": fake_cwd / "rel-proj" / "artifacts" / "logs" / "run.log",
        "absolute": absolute / "artifacts" / "logs" / "run.log",
        # The directory an unexpanded "~/demo" would have pointed at.
        "literal": fake_cwd / "~" / "demo" / "artifacts" / "logs" / "run.log",
    }
    for log in logs.values():
        log.parent.mkdir(parents=True)
        log.write_text("temporary", encoding="utf-8")

    result = runner.invoke(app, ["clean", "--workspace", arguments[target], "--force"])

    assert result.exit_code == 0, result.output
    assert "Cleaned 1" in result.output
    assert {name for name, log in logs.items() if not log.exists()} == {target}
