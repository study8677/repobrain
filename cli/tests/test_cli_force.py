"""Tests for rb init --force flag."""
from pathlib import Path

import pytest
from typer.testing import CliRunner

import rb_cli.cli as cli
from rb_cli.cli import app

runner = CliRunner()


@pytest.mark.parametrize("force", [False, True])
def test_init_reports_only_copied_templates(tmp_path: Path, monkeypatch, force: bool) -> None:
    """The output must distinguish copied templates from preserved custom files."""
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "custom.txt").write_text("template content", encoding="utf-8")
    (templates / "missing.txt").write_text("new template", encoding="utf-8")
    target = tmp_path / "project"
    target.mkdir()
    (target / "custom.txt").write_text("my customization", encoding="utf-8")
    monkeypatch.setattr(cli, "_get_templates_dir", lambda: templates)
    monkeypatch.setattr(cli.time, "sleep", lambda _: None)

    args = ["init", str(target)]
    if force:
        args.append("--force")
    result = runner.invoke(app, args)

    assert result.exit_code == 0, result.output
    assert (target / "missing.txt").read_text(encoding="utf-8") == "new template"
    assert "missing.txt" in result.output
    if force:
        assert (target / "custom.txt").read_text(encoding="utf-8") == "template content"
        assert "custom.txt" in result.output
    else:
        assert (target / "custom.txt").read_text(encoding="utf-8") == "my customization"
        assert "custom.txt" not in result.output
        assert "preserved" in result.output
        assert "--force" in result.output


@pytest.mark.parametrize("args", [[], ["--force"]])
def test_init_rejects_existing_file_target(tmp_path: Path, args: list[str]) -> None:
    """An existing file is refused with a short error and left as it was."""
    target = tmp_path / "notes[draft].txt"
    target.write_text("keep", encoding="utf-8")

    result = runner.invoke(app, ["init", str(target), *args])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # a clean exit, not a crash
    assert result.output.strip() == f"✗ Target is not a directory: {target.resolve()}"
    assert target.read_text(encoding="utf-8") == "keep"


def test_init_skips_existing_without_force(tmp_path: Path) -> None:
    """Without --force, existing files are not overwritten."""
    # First init
    result = runner.invoke(app, ["init", str(tmp_path)])
    assert result.exit_code == 0

    # Write a marker into an existing file to check it stays intact
    rb_dir = tmp_path / ".repobrain"
    if rb_dir.exists():
        md_files = list(rb_dir.glob("*.md"))
        if md_files:
            target = md_files[0]
            target.write_text("CUSTOM CONTENT", encoding="utf-8")

            # Second init without --force
            result = runner.invoke(app, ["init", str(tmp_path)])
            assert result.exit_code == 0

            # Custom content should be preserved
            assert target.read_text(encoding="utf-8") == "CUSTOM CONTENT"


def test_init_overwrites_with_force(tmp_path: Path) -> None:
    """With --force, existing files are overwritten."""
    # First init
    result = runner.invoke(app, ["init", str(tmp_path)])
    assert result.exit_code == 0

    # Write a marker into an existing file
    rb_dir = tmp_path / ".repobrain"
    if rb_dir.exists():
        md_files = list(rb_dir.glob("*.md"))
        if md_files:
            target = md_files[0]
            original = target.read_text(encoding="utf-8")
            target.write_text("CUSTOM CONTENT", encoding="utf-8")

            # Second init with --force
            result = runner.invoke(app, ["init", "--force", str(tmp_path)])
            assert result.exit_code == 0

            # File should be restored to original template content
            assert target.read_text(encoding="utf-8") == original


def test_init_bootstrap_files_defer_to_agents_md(tmp_path: Path) -> None:
    """Injected bootstrap files should defer to AGENTS.md."""
    result = runner.invoke(app, ["init", str(tmp_path)])
    assert result.exit_code == 0

    agents = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    claude = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    cursor = (tmp_path / ".cursorrules").read_text(encoding="utf-8")
    context = (tmp_path / "CONTEXT.md").read_text(encoding="utf-8")
    repobrain_rules = (tmp_path / ".repobrain" / "rules.md").read_text(
        encoding="utf-8"
    )

    assert "Beautiful is better than ugly." in agents
    assert "Namespaces are one honking great idea -- let's do more of those!" in agents
    assert "Authoritative behavior rules live in `AGENTS.md`." in claude
    assert "Use `AGENTS.md` as the single authoritative behavior file." in cursor
    assert "`AGENTS.md` is the single source of truth for agent behavior." in context
    assert "Behavioral rules are defined in `AGENTS.md`." in repobrain_rules
