"""Tests for rb clean outcome reporting."""
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from rb_cli.cli import app

runner = CliRunner()


def _clean_args(workspace: Path) -> list[str]:
    return ["clean", "--force", "--workspace", str(workspace)]


def test_clean_reports_directory_removal_failure(tmp_path: Path) -> None:
    stale = tmp_path / "artifacts" / "logs" / "stale"
    stale.mkdir(parents=True)

    def deny_rmtree(path, ignore_errors=False):
        if not ignore_errors:
            raise PermissionError("denied")

    with patch("rb_cli.cli.shutil.rmtree", side_effect=deny_rmtree) as remove:
        result = runner.invoke(app, _clean_args(tmp_path))

    assert result.exit_code == 0
    remove.assert_called_once_with(stale)
    assert stale.exists()
    assert "Cleaned 0 temporary files/directories" in result.output
    assert "1 failed" in result.output
    assert "stale" in result.output


def test_clean_reports_file_removal_failure(tmp_path: Path) -> None:
    logs = tmp_path / "artifacts" / "logs"
    logs.mkdir(parents=True)
    stale = logs / "stale.log"
    stale.write_text("keep", encoding="utf-8")

    with patch("rb_cli.cli.Path.unlink", side_effect=PermissionError("denied")):
        result = runner.invoke(app, _clean_args(tmp_path))

    assert result.exit_code == 0
    assert stale.read_text(encoding="utf-8") == "keep"
    assert "Cleaned 0 temporary files/directories" in result.output
    assert "1 failed" in result.output
    assert "stale.log" in result.output


def test_clean_continues_after_failure_and_counts_mixed_results(tmp_path: Path) -> None:
    logs = tmp_path / "artifacts" / "logs"
    logs.mkdir(parents=True)
    removed = logs / "removed.log"
    removed.write_text("delete", encoding="utf-8")
    stale = logs / "stale"
    stale.mkdir()

    with patch("rb_cli.cli.shutil.rmtree", side_effect=PermissionError("denied")):
        result = runner.invoke(app, _clean_args(tmp_path))

    assert result.exit_code == 0
    assert not removed.exists()
    assert stale.exists()
    assert "Cleaned 1 temporary files/directories" in result.output
    assert "1 failed" in result.output


def test_clean_preserves_confirmation_behavior(tmp_path: Path) -> None:
    logs = tmp_path / "artifacts" / "logs"
    logs.mkdir(parents=True)
    stale = logs / "stale.log"
    stale.write_text("keep", encoding="utf-8")

    with patch("rb_cli.cli.Path.unlink") as unlink, patch("rb_cli.cli.shutil.rmtree") as rmtree:
        result = runner.invoke(app, ["clean", "--workspace", str(tmp_path)], input="n\n")

    assert result.exit_code == 0
    assert "Aborted clean." in result.output
    assert stale.exists()
    unlink.assert_not_called()
    rmtree.assert_not_called()


def test_clean_preserves_gitkeep_and_existing_boundaries(tmp_path: Path) -> None:
    targets = [
        tmp_path / "artifacts" / "logs",
        tmp_path / ".repobrain" / "memory",
        tmp_path / "memory",
    ]
    for index, target in enumerate(targets):
        target.mkdir(parents=True)
        (target / f"old-{index}.log").write_text("delete", encoding="utf-8")
    gitkeep = targets[0] / ".gitkeep"
    gitkeep.write_text("", encoding="utf-8")
    decisions = tmp_path / ".repobrain" / "decisions" / "log.md"
    decisions.parent.mkdir(parents=True)
    decisions.write_text("keep", encoding="utf-8")
    outside = tmp_path / "keep.txt"
    outside.write_text("keep", encoding="utf-8")

    result = runner.invoke(app, _clean_args(tmp_path))

    assert result.exit_code == 0, result.output
    assert "Cleaned 3 temporary files/directories" in result.output
    assert "failed" not in result.output
    assert gitkeep.exists()
    assert decisions.read_text(encoding="utf-8") == "keep"
    assert outside.read_text(encoding="utf-8") == "keep"
    for index, target in enumerate(targets):
        assert not (target / f"old-{index}.log").exists()
