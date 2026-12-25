"""Tests for home-relative path expansion in the workspace commands and init."""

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


def test_ask_expands_home_relative_and_absolute_workspace(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    abs_dir = tmp_path / "abs-proj"
    fake_home.mkdir(exist_ok=True)
    fake_cwd.mkdir(exist_ok=True)
    abs_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(fake_cwd)

    seen: list[Path] = []
    monkeypatch.setattr("rb_cli.cli._run_hub", lambda ws, *args: seen.append(ws) or 0)

    for raw, expected in [
        ("~/demo", (fake_home / "demo").resolve()),
        ("rel-proj", (fake_cwd / "rel-proj").resolve()),
        (str(abs_dir), abs_dir.resolve()),
    ]:
        result = runner.invoke(app, ["ask", "how does auth work?", "--workspace", raw])
        assert result.exit_code == 0, result.output
        assert seen[-1] == expected
    assert not (fake_cwd / "~").exists()


def test_clean_expands_home_relative_and_absolute_workspace(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    abs_dir = tmp_path / "abs-proj"
    fake_home.mkdir(exist_ok=True)
    fake_cwd.mkdir(exist_ok=True)
    abs_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(fake_cwd)

    for raw, root in [
        ("~/demo", fake_home / "demo"),
        ("rel-proj", fake_cwd / "rel-proj"),
        (str(abs_dir), abs_dir),
    ]:
        mem_file = root / ".repobrain" / "memory" / "note.md"
        mem_file.parent.mkdir(parents=True)
        mem_file.write_text("stale\n", encoding="utf-8")
        result = runner.invoke(app, ["clean", "--workspace", raw, "--force"])
        assert result.exit_code == 0, result.output
        assert not mem_file.exists()
    assert not (fake_cwd / "~").exists()


def test_init_expands_home_relative_and_absolute_target(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    abs_dir = tmp_path / "abs-proj"
    templates = tmp_path / "templates"
    for directory in (fake_home, fake_cwd, templates):
        directory.mkdir(exist_ok=True)
    (templates / "AGENTS.md").write_text("template\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr("rb_cli.cli._get_templates_dir", lambda: templates)
    monkeypatch.setattr("rb_cli.cli.time.sleep", lambda _: None)
    monkeypatch.chdir(fake_cwd)

    for raw, root in [
        ("~/demo", fake_home / "demo"),
        ("rel-proj", fake_cwd / "rel-proj"),
        (str(abs_dir), abs_dir),
    ]:
        result = runner.invoke(app, ["init", raw])
        assert result.exit_code == 0, result.output
        assert (root / "AGENTS.md").read_text(encoding="utf-8") == "template\n"
        assert (root / "artifacts" / "logs").is_dir()
    assert not (fake_cwd / "~").exists()


def test_init_keeps_customized_files_of_a_home_relative_target(tmp_path: Path, monkeypatch) -> None:
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    templates = tmp_path / "templates"
    for directory in (fake_home / "demo", fake_cwd, templates):
        directory.mkdir(parents=True, exist_ok=True)
    (templates / "AGENTS.md").write_text("template\n", encoding="utf-8")
    customized = fake_home / "demo" / "AGENTS.md"
    customized.write_text("my rules\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr("rb_cli.cli._get_templates_dir", lambda: templates)
    monkeypatch.setattr("rb_cli.cli.time.sleep", lambda _: None)
    monkeypatch.chdir(fake_cwd)

    result = runner.invoke(app, ["init", "~/demo"])
    assert result.exit_code == 0, result.output
    assert customized.read_text(encoding="utf-8") == "my rules\n"
    assert "Created directory" not in result.output

    result = runner.invoke(app, ["init", "~/demo", "--force"])
    assert result.exit_code == 0, result.output
    assert customized.read_text(encoding="utf-8") == "template\n"
