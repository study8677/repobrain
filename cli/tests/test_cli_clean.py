"""Tests for rb doctor --clean reporting of successful and incomplete removals."""

import shutil
from pathlib import Path

import pytest
from rb_cli.cli import app
from typer.testing import CliRunner

runner = CliRunner()


@pytest.fixture(autouse=True)
def offline_config(monkeypatch):
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")


def test_clean_reports_failed_directory_removal(tmp_path: Path, monkeypatch) -> None:
    """A directory that cannot be removed is not counted as cleaned."""
    logs = tmp_path / "artifacts" / "logs"
    stuck_dir = logs / "stuck-dir"
    stuck_dir.mkdir(parents=True)
    (stuck_dir / "nested.txt").write_text("keep me", encoding="utf-8")

    real_rmtree = shutil.rmtree

    def failing_rmtree(path, *args, **kwargs):
        if Path(path) == stuck_dir:
            raise OSError("Permission denied")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", failing_rmtree)
    result = runner.invoke(
        app, ["doctor", "--clean", "--workspace", str(tmp_path), "--force"]
    )

    assert result.exit_code == 1
    assert "Cleaned 0" in result.output
    assert "Incomplete cleanup: 1" in result.output
    assert str(stuck_dir) in result.output
    assert stuck_dir.exists()


def test_clean_reports_failed_file_removal(tmp_path: Path, monkeypatch) -> None:
    """A file that cannot be unlinked is not counted as cleaned."""
    memory = tmp_path / "artifacts" / "logs"
    memory.mkdir(parents=True)
    blocked = memory / "blocked.txt"
    blocked.write_text("keep me", encoding="utf-8")

    real_unlink = Path.unlink

    def failing_unlink(self: Path, *args, **kwargs):
        if self == blocked:
            raise OSError("Read-only file system")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", failing_unlink)
    result = runner.invoke(
        app, ["doctor", "--clean", "--workspace", str(tmp_path), "--force"]
    )

    assert result.exit_code == 1
    assert "Cleaned 0" in result.output
    assert "Incomplete cleanup: 1" in result.output
    assert str(blocked) in result.output
    assert blocked.exists()


def test_clean_reports_mixed_success_and_failures(tmp_path: Path, monkeypatch) -> None:
    """Only successful removals are counted; failures are listed and preserved."""
    logs = tmp_path / "artifacts" / "logs"
    memory = tmp_path / ".repobrain" / "memory"
    logs.mkdir(parents=True)
    memory.mkdir(parents=True)

    good_file = logs / "good.txt"
    good_file.write_text("temporary", encoding="utf-8")
    good_dir = logs / "good-dir"
    good_dir.mkdir()
    (good_dir / "nested.txt").write_text("temporary", encoding="utf-8")
    stuck_dir = logs / "stuck-dir"
    stuck_dir.mkdir()
    (stuck_dir / "nested.txt").write_text("keep me", encoding="utf-8")
    stuck_file = logs / "stuck.txt"
    stuck_file.write_text("keep me", encoding="utf-8")
    gitkeep = logs / ".gitkeep"
    gitkeep.write_text("", encoding="utf-8")
    good_memory_file = memory / "good-memory.txt"
    good_memory_file.write_text("temporary", encoding="utf-8")
    unrelated = tmp_path / "keep-me.txt"
    unrelated.write_text("outside cleanup scope", encoding="utf-8")

    real_rmtree = shutil.rmtree

    def failing_rmtree(path, *args, **kwargs):
        if Path(path) == stuck_dir:
            raise OSError("Directory busy")
        return real_rmtree(path, *args, **kwargs)

    real_unlink = Path.unlink

    def failing_unlink(self: Path, *args, **kwargs):
        if self == stuck_file:
            raise OSError("Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", failing_rmtree)
    monkeypatch.setattr(Path, "unlink", failing_unlink)
    result = runner.invoke(
        app, ["doctor", "--clean", "--workspace", str(tmp_path), "--force"]
    )

    assert result.exit_code == 1
    assert "Cleaned 2" in result.output
    assert "Incomplete cleanup: 2" in result.output
    assert str(stuck_file) in result.output
    assert str(stuck_dir) in result.output
    assert not good_file.exists()
    assert not good_dir.exists()
    assert good_memory_file.exists()
    assert stuck_file.exists()
    assert stuck_dir.exists()
    assert gitkeep.exists()
    assert unrelated.exists()


def test_clean_reports_full_success_without_incomplete_warning(tmp_path: Path) -> None:
    """All-successful cleanup exits 0 and keeps the original success message."""
    logs = tmp_path / "artifacts" / "logs"
    logs.mkdir(parents=True)
    good_file = logs / "good.txt"
    good_file.write_text("temporary", encoding="utf-8")
    good_dir = logs / "good-dir"
    good_dir.mkdir()
    (good_dir / "nested.txt").write_text("temporary", encoding="utf-8")

    result = runner.invoke(
        app, ["doctor", "--clean", "--workspace", str(tmp_path), "--force"]
    )

    assert result.exit_code == 0
    assert "Cleaned 2" in result.output
    assert "Incomplete cleanup" not in result.output
    assert not good_file.exists()
    assert not good_dir.exists()


def test_clean_aborts_without_confirmation(tmp_path: Path) -> None:
    """Declining the confirmation prompt leaves temporary files untouched."""
    memory = tmp_path / "artifacts" / "logs"
    memory.mkdir(parents=True)
    leftover = memory / "leftover.txt"
    leftover.write_text("keep me", encoding="utf-8")

    result = runner.invoke(
        app, ["doctor", "--clean", "--workspace", str(tmp_path)], input="n\n"
    )

    assert "Aborted" in result.output
    assert leftover.exists()


def test_clean_preserves_persisted_memory(tmp_path: Path) -> None:
    """rb doctor --clean must never delete .repobrain/memory/."""
    memory = tmp_path / ".repobrain" / "memory"
    memory.mkdir(parents=True)
    kept = memory / "reports.md"
    kept.write_text("persist", encoding="utf-8")

    result = runner.invoke(
        app, ["doctor", "--clean", "--workspace", str(tmp_path), "--force"]
    )

    assert result.exit_code == 0
    assert kept.read_text(encoding="utf-8") == "persist"


def test_doctor_alone_never_removes_logs(tmp_path: Path) -> None:
    logs = tmp_path / "artifacts" / "logs"
    logs.mkdir(parents=True)
    file = logs / "run.log"
    file.write_bytes(b"keep")
    result = runner.invoke(app, ["doctor", "-w", str(tmp_path)])
    assert result.exit_code == 0 and file.read_bytes() == b"keep"
    result = runner.invoke(app, ["doctor", "-w", str(tmp_path), "--force"])
    assert result.exit_code == 2 and file.read_bytes() == b"keep"


@pytest.mark.parametrize("link", ["artifacts", "artifacts/logs"])
def test_clean_refuses_linked_log_directories(tmp_path: Path, link: str) -> None:
    root = tmp_path / "project"
    logs = tmp_path / "elsewhere" / "logs"
    logs.mkdir(parents=True)
    file = logs / "keep"
    file.write_bytes(b"outside")
    destination = root / link
    destination.parent.mkdir(parents=True)
    try:
        destination.symlink_to(
            tmp_path / "elsewhere" / Path(link).relative_to("artifacts"),
            target_is_directory=True,
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege required")
        raise
    result = runner.invoke(app, ["doctor", "--clean", "--force", "-w", str(root)])
    assert result.exit_code == 1 and "Refusing" in result.output
    assert file.read_bytes() == b"outside"
