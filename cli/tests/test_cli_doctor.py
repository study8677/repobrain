"""Tests for rb doctor diagnostics."""
from __future__ import annotations

import json
import subprocess
import builtins
import pytest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from rb_cli.cli import app

runner = CliRunner()
_ORIGINAL_IMPORT = builtins.__import__


def _write_env(workspace: Path) -> None:
    (workspace / ".env").write_text(
        "\n".join(
            [
                "OPENAI_BASE_URL=https://api.example.test/v1",
                "OPENAI_API_KEY=sk-test-1234567890",
                "OPENAI_MODEL=gpt-test",
            ]
        ),
        encoding="utf-8",
    )


def _write_knowledge(workspace: Path) -> None:
    rb_dir = workspace / ".repobrain"
    agents_dir = rb_dir / "agents"
    agents_dir.mkdir(parents=True)
    (rb_dir / "map.md").write_text("# Map\n", encoding="utf-8")
    (agents_dir / "core.md").write_text("# Core\n", encoding="utf-8")
    (rb_dir / ".last_refresh_sha").write_text("abc123\n", encoding="utf-8")
    (rb_dir / "status.json").write_text(
        json.dumps(
            {
                "refresh_run_id": "test",
                "overall_status": "success",
                "modules": {"core": "success"},
                "groups": {"core/default": "success"},
            }
        ),
        encoding="utf-8",
    )


def _git_run_with_lag(lag: int):
    def fake_run(cmd, **kwargs):
        if cmd[:3] == ["git", "rev-parse", "--is-inside-work-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:3] == ["git", "rev-list", "--count"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{lag}\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    return fake_run


def _mock_provider_ok():
    response = MagicMock()
    response.raise_for_status.return_value = None
    return patch("requests.get", return_value=response)


def _import_without_requests(name, *args, **kwargs):
    if name == "requests":
        raise ImportError("No module named requests")
    return _ORIGINAL_IMPORT(name, *args, **kwargs)


def test_doctor_happy_path(tmp_path: Path, monkeypatch) -> None:
    """rb doctor exits 0 when engine, env, provider, and knowledge are healthy."""
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
        with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(0)):
            with _mock_provider_ok():
                result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ Engine install: rb-ask at /usr/local/bin/rb-ask" in result.output
    assert "OPENAI_API_KEY=sk-t...7890" in result.output
    assert "✓ Provider reachability: GET https://api.example.test/v1/models ok" in result.output
    assert "✓ Knowledge base health:" in result.output
    assert "0 commit(s) behind HEAD" in result.output


def test_doctor_provider_uses_urllib_when_requests_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Provider check falls back to urllib if requests is unavailable."""
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
        with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(0)):
            with patch("builtins.__import__", side_effect=_import_without_requests):
                with patch("rb_cli.cli.urllib.request.urlopen", return_value=nullcontext()):
                    result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ Provider reachability: GET https://api.example.test/v1/models ok" in result.output


def test_doctor_missing_env_is_blocking(tmp_path: Path, monkeypatch) -> None:
    """Missing workspace .env is a blocking doctor failure."""
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
        with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(0)):
            result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "✗ .env config: .env missing; run rb-setup" in result.output
    assert "⚠ Provider reachability:" in result.output


def test_doctor_accepts_process_env_without_dotenv(tmp_path: Path, monkeypatch) -> None:
    """Process-level provider configuration is valid without a workspace .env."""
    _write_knowledge(tmp_path)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-1234567890")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test")
    monkeypatch.delenv("RB_HOST_RUNNER", raising=False)

    with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
        with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(0)):
            with _mock_provider_ok():
                result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ process env config:" in result.output
    assert "OPENAI_API_KEY=sk-t...7890" in result.output


def test_doctor_accepts_generic_host_runner(tmp_path: Path, monkeypatch) -> None:
    """A generic host runner with a command needs no OpenAI-compatible config."""
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "claude -p --add-dir {workspace}")

    with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
        with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(0)):
            result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ process env config: RB_HOST_RUNNER=generic" in result.output
    assert "⚠ Provider reachability: generic host runner is not checked" in result.output


def test_doctor_generic_host_runner_requires_non_empty_command(
    tmp_path: Path, monkeypatch
) -> None:
    """RB_HOST_RUNNER=generic reports missing RB_HOST_COMMAND clearly."""
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "   ")

    with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
        with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(0)):
            result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        "✗ process env config: missing RB_HOST_COMMAND for RB_HOST_RUNNER=generic; run rb-setup"
        in result.output
    )
    assert (
        "⚠ Provider reachability: provider not checked because RB_HOST_COMMAND is missing"
        in result.output
    )


def test_doctor_engine_not_installed_is_blocking(tmp_path: Path, monkeypatch) -> None:
    """Doctor reports a blocking failure when no engine path is available."""
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with patch("rb_cli.cli.shutil.which", return_value=None):
        with patch("rb_cli.cli.find_spec", return_value=None):
            with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(0)):
                with _mock_provider_ok():
                    result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "✗ Engine install: not found; install:" in result.output


def test_doctor_reports_stale_knowledge(tmp_path: Path, monkeypatch) -> None:
    """Doctor reports stale knowledge when .last_refresh_sha is behind HEAD."""
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
        with patch("rb_cli.cli.subprocess.run", side_effect=_git_run_with_lag(3)):
            with _mock_provider_ok():
                result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "⚠ Knowledge base health:" in result.output
    assert "3 commit(s) behind HEAD" in result.output


def test_versioned_doctor_follows_checked_out_commit(tmp_path: Path, monkeypatch) -> None:
    """Doctor uses an older exact generation, not the last-refreshed branch."""
    pytest.importorskip("repobrain_engine")
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub.incremental import build_workspace_snapshot, save_snapshot
    from repobrain_engine.hub.refresh_lifecycle import generation_config
    from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text, create_generation, promote_generation
    from rb_cli.cli import _active_knowledge_root, _git_commit_lag

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "core.hooksPath", str(tmp_path / ".git" / "no-hooks"))
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    reset_settings()

    def save_version(value):
        (tmp_path / "app.py").write_text(f"def value(): return {value}\n")
        git("add", "app.py")
        git("commit", "-qm", f"修改数值为 {value}")
        head = git("rev-parse", "HEAD")
        root = create_generation(tmp_path, f"version-{value}", clone_active=False)
        snapshot = build_workspace_snapshot(tmp_path, head)
        save_snapshot(root, snapshot)
        for group in snapshot["groups"].values():
            atomic_write_text(root / group["artifact_path"], "# Knowledge\n")
        atomic_write_text(root / "map.md", "# Map\n")
        atomic_write_json(root / "status.json", {
            "refresh_run_id": "test", "overall_status": "success", "head_sha": head,
            "stages": {"module_docs": "success"},
        })
        atomic_write_json(root / "refresh_config.json", generation_config())
        promote_generation(tmp_path, generation=root.name, head_sha=head,
                           merkle_root=snapshot["merkle_root"])
        return head, root

    try:
        first, root = save_version(1)
        save_version(2)
        git("checkout", "-q", "--detach", first)
        other = tmp_path.parent / "other-project"
        other.mkdir(exist_ok=True)
        (other / ".env").write_text("RB_HOST_COMMAND=unrelated-runner\n")
        monkeypatch.setenv("WORKSPACE_PATH", str(other))
        reset_settings()
        assert _active_knowledge_root(tmp_path) == root
        assert "knowledge matches current commit" in _git_commit_lag(tmp_path)
        git("commit", "--allow-empty", "-qm", "尚未生成知识的新提交")
        assert _active_knowledge_root(tmp_path) == root
        assert "knowledge from ancestor commit" in _git_commit_lag(tmp_path)
    finally:
        reset_settings()


def _write_scan_only_generation(tmp_path: Path, monkeypatch) -> str:
    """Build a real scan-only generation (no model) the way rb-refresh does."""
    pytest.importorskip("repobrain_engine")
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub.incremental import build_workspace_snapshot, save_snapshot
    from repobrain_engine.hub.refresh_lifecycle import generation_config
    from repobrain_engine.hub.storage import (
        atomic_write_json, atomic_write_text, create_generation, promote_generation,
    )

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "core.hooksPath", str(tmp_path / ".git" / "no-hooks"))
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    reset_settings()
    (tmp_path / "app.py").write_text("def value(): return 1\n")
    git("add", "app.py")
    git("commit", "-qm", "fixture baseline")
    head = git("rev-parse", "HEAD")
    root = create_generation(tmp_path, "scan-only-1", clone_active=False)
    snapshot = build_workspace_snapshot(tmp_path, head)
    save_snapshot(root, snapshot)
    for group in snapshot["groups"].values():
        atomic_write_text(root / group["artifact_path"], "# Static index\n")
    (root / "agents").mkdir(exist_ok=True)
    atomic_write_json(root / "status.json", {
        "refresh_run_id": "test", "overall_status": "success", "head_sha": head,
        "stages": {"module_docs": "skipped"},
    })
    atomic_write_json(root / "refresh_config.json", generation_config())
    promote_generation(tmp_path, generation=root.name, head_sha=head,
                       merkle_root=snapshot["merkle_root"])
    reset_settings()
    return head


def test_doctor_accepts_healthy_scan_only_index(tmp_path: Path, monkeypatch) -> None:
    """A current scan-only generation is healthy: rb-context can use it, and
    doctor must not claim model-generated documents exist (#150)."""
    pytest.importorskip("repobrain_engine")
    _write_env(tmp_path)
    monkeypatch.delenv("RB_REFRESH_SCAN_ONLY", raising=False)
    from repobrain_engine.config import reset_settings
    reset_settings()
    try:
        _write_scan_only_generation(tmp_path, monkeypatch)
        monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
        reset_settings()
        for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
            monkeypatch.delenv(key, raising=False)
        from rb_cli.cli import _active_knowledge_root
        assert _active_knowledge_root(tmp_path) != tmp_path / ".repobrain" / "unavailable"

        with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
            with _mock_provider_ok():
                result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

        assert result.exit_code == 0
        assert "✓ Knowledge base health:" in result.output
        assert "scan-only" in result.output
        assert "missing" not in result.output
        health_line = next(
            line for line in result.output.splitlines() if "Knowledge base health:" in line
        )
        assert "run rb-refresh" not in health_line
    finally:
        reset_settings()


def test_doctor_damaged_scan_only_generation_still_warns(tmp_path: Path, monkeypatch) -> None:
    """A damaged active generation keeps its warning; only healthy scan-only
    indexes are reclassified (#150)."""
    pytest.importorskip("repobrain_engine")
    _write_env(tmp_path)
    monkeypatch.delenv("RB_REFRESH_SCAN_ONLY", raising=False)
    from repobrain_engine.config import reset_settings
    reset_settings()
    try:
        head = _write_scan_only_generation(tmp_path, monkeypatch)
        monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
        reset_settings()
        # Damage the active generation's snapshot: _git_commit_lag reads it
        # and must surface the damage, not crash doctor.
        pointer = json.loads(
            (tmp_path / ".repobrain" / "current.json").read_text(encoding="utf-8")
        )
        root = tmp_path / ".repobrain" / "generations" / pointer["generation"]
        (root / "snapshot.json").write_text("{broken", encoding="utf-8")
        for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
            monkeypatch.delenv(key, raising=False)

        with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
            with _mock_provider_ok():
                result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

        # No crash, no exit-code change (a ⚠ is a warning, not a blocker):
        # the damage is named and the fix is suggested.
        assert result.exit_code == 0
        assert "knowledge snapshot damaged" in result.output
        assert "run rb-refresh" in result.output
    finally:
        reset_settings()


def test_doctor_does_not_call_mismatched_model_knowledge_healthy(
    tmp_path: Path, monkeypatch
) -> None:
    """A model-backed generation the provider-backed selection passed over
    (its config record carries no fingerprint, so the strict selection
    treats it as damaged) must not be reclassified healthy by the scan-only
    fallback: only a scan-only generation may stand in (#150 review)."""
    _write_env(tmp_path)
    pytest.importorskip("repobrain_engine")
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub.incremental import build_workspace_snapshot, save_snapshot
    from repobrain_engine.hub.storage import (
        atomic_write_json, atomic_write_text, create_generation, promote_generation,
    )
    try:
        monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
        monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
        reset_settings()

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

        git("init", "-q")
        git("config", "user.email", "test@example.com")
        git("config", "user.name", "Test")
        git("config", "core.hooksPath", str(tmp_path / ".git" / "no-hooks"))
        (tmp_path / "app.py").write_text("def value(): return 1\n")
        git("add", "app.py")
        git("commit", "-qm", "fixture baseline")
        head = git("rev-parse", "HEAD")
        root = create_generation(tmp_path, "model-1", clone_active=False)
        snapshot = build_workspace_snapshot(tmp_path, head)
        save_snapshot(root, snapshot)
        for group in snapshot["groups"].values():
            atomic_write_text(root / group["artifact_path"], "# Knowledge\n")
        (root / "agents").mkdir(exist_ok=True)
        atomic_write_text(root / "map.md", "# Module Map\n")
        atomic_write_text(root / "agents" / "core.md", "# Core\n")
        atomic_write_json(root / "status.json", {
            "refresh_run_id": "test", "overall_status": "success", "head_sha": head,
            "stages": {"module_docs": "success"},
        })
        # A model-backed record an older build wrote without a fingerprint:
        # the provider-backed selection treats it as damaged and skips it.
        atomic_write_json(root / "refresh_config.json", {
            "schema_version": 1, "scan_only": False,
            "grouping_version": "functional-groups-v1",
        })
        promote_generation(tmp_path, generation=root.name, head_sha=head,
                           merkle_root=snapshot["merkle_root"])
        for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
            monkeypatch.delenv(key, raising=False)
        reset_settings()

        with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
            with _mock_provider_ok():
                result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

        assert "⚠ Knowledge base health:" in result.output
        assert "scan-only" not in result.output
    finally:
        reset_settings()


def test_doctor_survives_damaged_scan_config(tmp_path: Path, monkeypatch) -> None:
    """A damaged refresh_config.json degrades to the ordinary diagnostics
    instead of crashing doctor (#150 review)."""
    _write_env(tmp_path)
    pytest.importorskip("repobrain_engine")
    from repobrain_engine.config import reset_settings
    import json as _json
    try:
        head = _write_scan_only_generation(tmp_path, monkeypatch)
        monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
        reset_settings()
        pointer = _json.loads(
            (tmp_path / ".repobrain" / "current.json").read_text(encoding="utf-8")
        )
        root = tmp_path / ".repobrain" / "generations" / pointer["generation"]
        (root / "refresh_config.json").write_text("null", encoding="utf-8")
        for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
            monkeypatch.delenv(key, raising=False)

        with patch("rb_cli.cli.shutil.which", return_value="/usr/local/bin/rb-ask"):
            with _mock_provider_ok():
                result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

        # No crash: doctor completed and reported the knowledge line.
        assert "Knowledge base health:" in result.output
        assert "scan-only" not in result.output
        assert head  # the fixture ran
    finally:
        reset_settings()
