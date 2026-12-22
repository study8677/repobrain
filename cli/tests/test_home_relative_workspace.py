"""Tests for home-relative workspace expansion in report and log-decision commands."""

from __future__ import annotations

from pathlib import Path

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
