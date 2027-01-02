"""Tests for rb doctor diagnostics."""
from __future__ import annotations

import builtins
import json
import subprocess
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.util import find_spec
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import pytest
from rb_cli.cli import app
from typer.testing import CliRunner

runner = CliRunner()
_ORIGINAL_IMPORT = builtins.__import__
_CONFIG_HINT = (
    "configure .env (see INSTALL.md), or run /repobrain:rb-setup (Claude Code) "
    "or /rb-setup (Codex CLI)"
)


@pytest.fixture(autouse=True)
def isolated_provider(monkeypatch):
    """Keep the operator's real provider settings out of doctor tests."""
    for key in (
        "OPENAI_BASE_URL", "OPENAI_API_BASE", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER",
        "RB_HOST_COMMAND", "RB_HOST_OUTPUT_MODE", "RB_REFRESH_SCAN_ONLY",
    ):
        monkeypatch.delenv(key, raising=False)


def test_export_quotes_and_empty_process_values_match_engine(tmp_path, monkeypatch):
    from rb_cli.doctor_provider import load_workspace_env

    (tmp_path / ".env").write_text(
        "export RB_HOST_RUNNER='generic'  # tool\n"
        'export RB_HOST_COMMAND="demo --cfg=#main {prompt_file}"\n'
        "export OPENAI_BASE_URL=https://example.test/v1\n"
        "export OPENAI_API_KEY=fixture-token\n"
        "export openai_model=文件值\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "")
    found, values, _ = load_workspace_env(tmp_path)
    assert found
    assert values["RB_HOST_RUNNER"] == "generic"
    assert values["RB_HOST_COMMAND"] == "demo --cfg=#main {prompt_file}"
    assert values["OPENAI_MODEL"] == "文件值"
    assert values["OPENAI_API_KEY"] == ""
    if find_spec("repobrain_engine"):
        from repobrain_engine.config import Settings

        settings = Settings(PROJECT_ROOT=str(tmp_path), _env_file=str(tmp_path / ".env"))
        for name in values:
            assert getattr(settings, name) == values[name]


def test_doctor_resolves_openai_api_base_before_probing(tmp_path, monkeypatch):
    from rb_cli.doctor_provider import load_workspace_env, provider_routes

    (tmp_path / ".env").write_text("OPENAI_BASE_URL=https://api.openai.com/v1\nOPENAI_MODEL=\n")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setenv("OPENAI_API_BASE", "https://gateway.invalid/v1")
    _, values, _ = load_workspace_env(tmp_path)
    assert values["OPENAI_BASE_URL"] == "https://gateway.invalid/v1"
    assert provider_routes(values).ask == "api"
    assert not provider_routes(values).problem


def test_doctor_offline_by_default_and_explains_mixed_routes(tmp_path):
    _write_env(tmp_path)
    with (tmp_path / ".env").open("a", encoding="utf-8") as stream:
        stream.write("\nexport RB_HOST_RUNNER=codex\n")
    with patch("shutil.which", return_value="/opt/bin/rb-ask"), \
            patch("subprocess.run", side_effect=_git_run_with_lag(0)), \
            _mock_provider_ok() as provider:
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])
    assert result.exit_code == 0, result.exception
    provider.assert_not_called()
    assert "ask=codex" in result.output and "refresh=api" in result.output
    assert "--check-provider" in result.output
    assert "7890" not in result.output


def test_doctor_bad_host_does_not_report_api_success(tmp_path):
    _write_env(tmp_path)
    with (tmp_path / ".env").open("a", encoding="utf-8") as stream:
        stream.write("\nRB_HOST_RUNNER=unsupported\n")
    with patch("shutil.which", return_value="/opt/bin/rb-ask"), _mock_provider_ok() as provider:
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])
    assert result.exit_code == 1
    assert "unsupported RB_HOST_RUNNER" in result.output
    assert _CONFIG_HINT in result.output
    assert "refresh=api" in result.output
    provider.assert_not_called()


@pytest.mark.parametrize(
    "configuration, expected",
    [
        ({"OPENAI_BASE_URL": "http://localhost:11434/v1"}, "ask=api, refresh=api"),
        ({"OPENAI_API_KEY": "test-key"}, "ask=api, refresh=api"),
        ({"RB_HOST_RUNNER": "codex", "RB_REFRESH_SCAN_ONLY": "on"}, "ask=codex, refresh=scan-only"),
        ({"OPENAI_API_KEY": "test-key", "RB_HOST_RUNNER": "generic",
          "RB_HOST_COMMAND": "test-runner"}, "ask=generic, refresh=api"),
    ],
)
def test_doctor_uses_runtime_backend_precedence(tmp_path, monkeypatch, configuration, expected):
    for name, value in configuration.items():
        monkeypatch.setenv(name, value)
    with patch("shutil.which", return_value="/opt/bin/rb-ask"), _mock_provider_ok() as provider:
        result = runner.invoke(app, ["doctor", "-w", str(tmp_path)])
    assert result.exit_code == 0 and expected in result.output
    assert "test-key" not in result.output
    provider.assert_not_called()


@pytest.mark.parametrize(
    "base, key, reason",
    [
        ("https://api.example.test/v1", None, "different sources"),
        ("https://example.test/${SAMPLE_TOKEN}", "fixture-key", "interpolated"),
        ("https://example.test/v1", "${SAMPLE_TOKEN}", "interpolated"),
        ("http://api.example.test/v1", "fixture-key", "HTTPS"),
        ("https://user:secret-marker@api.example.test/v1", "fixture-key", "credentials"),
        ("https://api.example.test/v1?token=secret-marker", "fixture-key", "query"),
        ("https://api.example.test/v1#secret-marker", "fixture-key", "fragment"),
    ],
)
def test_check_provider_rejects_unsafe_probes_without_disabling_http_config(
    tmp_path, monkeypatch, base, key, reason,
):
    monkeypatch.setenv("SAMPLE_TOKEN", "secret-marker")
    config = f"OPENAI_BASE_URL={base}\n"
    if key is None:
        monkeypatch.setenv("OPENAI_API_KEY", "secret-marker")
    else:
        config += f"OPENAI_API_KEY={key}\n"
    (tmp_path / ".env").write_text(config, encoding="utf-8")
    with patch("shutil.which", return_value="/opt/bin/rb-ask"), _mock_provider_ok() as provider:
        result = runner.invoke(app, ["doctor", "-w", str(tmp_path), "--check-provider"])
    assert result.exit_code == 0
    assert "provider not checked" in result.output and reason in result.output
    assert "secret-marker" not in result.output and "fixture-key" not in result.output
    provider.assert_not_called()


def test_provider_rejects_real_redirect_and_keeps_credentials_local(tmp_path, monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(302 if self.path == "/v1/models" else 200)
            self.send_header("Location", "/other")
            self.end_headers()

        def log_message(self, *args):
            return

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setenv("NO_PROXY", "*")
        monkeypatch.setenv("no_proxy", "*")
        monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-value")
        worker = Thread(target=server.serve_forever, args=(0.01,))
        worker.start()
        try:
            with patch("shutil.which", return_value="/opt/bin/rb-ask"):
                result = runner.invoke(app, ["doctor", "-w", str(tmp_path), "--check-provider"])
        finally:
            server.shutdown()
            worker.join()
    assert result.exit_code == 0
    assert seen == [("/v1/models", "Bearer synthetic-test-value")]
    assert "HTTP 302" in result.output and "synthetic-test-value" not in result.output


def test_only_selected_host_is_probed_and_raw_errors_are_never_echoed(tmp_path, monkeypatch):
    _write_env(tmp_path)
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")

    def child(cmd, **kwargs):
        if cmd[1:] == ["login", "status"]:
            assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
            return subprocess.CompletedProcess(cmd, 1, stderr="secret-marker")
        return _git_run_with_lag(0)(cmd, **kwargs)

    with patch("shutil.which", return_value="/opt/bin/codex"), \
            patch("subprocess.run", side_effect=child), _mock_provider_ok() as provider:
        result = runner.invoke(app, ["doctor", "-w", str(tmp_path), "--check-provider"])
    provider.assert_not_called()
    assert result.exit_code == 0 and "codex login status exited 1" in result.output
    assert "secret-marker" not in result.output


def test_api_error_cannot_expose_request_details(tmp_path):
    _write_env(tmp_path)
    with patch("shutil.which", return_value="/opt/bin/rb-ask"), \
            patch("urllib.request.OpenerDirector.open", side_effect=OSError("secret-marker")):
        result = runner.invoke(app, ["doctor", "-w", str(tmp_path), "--check-provider"])
    assert result.exit_code == 0 and "GET /models failed (OSError)" in result.output
    assert "secret-marker" not in result.output


def test_unreadable_env_and_malformed_state_do_not_print_values(tmp_path):
    _write_knowledge(tmp_path)
    (tmp_path / ".env").write_bytes(b"SECRET=private-marker\xff")
    (tmp_path / ".repobrain/status.json").write_text('{"modules":{"key":["private-marker"]}}', encoding="utf-8")
    with patch("shutil.which", return_value="/opt/bin/rb-ask"):
        result = runner.invoke(app, ["doctor", "-w", str(tmp_path)])
    assert result.exit_code == 1
    assert "private-marker" not in result.output
    assert "unreadable (UnicodeDecodeError)" in result.output
    assert "status.json unreadable" in result.output


def _write_env(workspace: Path) -> None:
    (workspace / ".env").write_text(
        "OPENAI_BASE_URL=https://api.example.test/v1\n"
        "OPENAI_API_KEY=sk-test-1234567890\n"
        "OPENAI_MODEL=gpt-test",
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
        assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"
        assert kwargs["stdin"] == subprocess.DEVNULL
        if cmd[:3] == ["git", "rev-parse", "--is-inside-work-tree"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
        if cmd[:4] == ["git", "rev-list", "--left-right", "--count"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"0\t{lag}\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    return fake_run


def _mock_provider_ok():
    return patch("urllib.request.OpenerDirector.open", return_value=nullcontext())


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

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
        _mock_provider_ok() as provider,
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path), "--check-provider"])

    assert result.exit_code == 0
    provider.assert_called_once()
    request = provider.call_args.args[0]
    assert request.full_url == "https://api.example.test/v1/models"
    assert request.has_header("Authorization")
    assert "✓ Engine install: rb-ask at /usr/local/bin/rb-ask" in result.output
    assert "OPENAI_API_KEY=configured" in result.output
    assert "sk-t" not in result.output and "7890" not in result.output
    assert "✓ Provider reachability: GET /models ok" in result.output
    assert "✓ Knowledge base health:" in result.output
    assert "0 commit(s) behind HEAD" in result.output


def test_doctor_provider_uses_urllib_when_requests_missing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The standalone provider check uses urllib without requests."""
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
        patch("builtins.__import__", side_effect=_import_without_requests),
        _mock_provider_ok() as provider,
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path), "--check-provider"])

    assert result.exit_code == 0
    assert provider.call_args.args[0].full_url == "https://api.example.test/v1/models"
    assert "✓ Provider reachability: GET /models ok" in result.output


def test_doctor_reports_missing_configuration(tmp_path: Path, monkeypatch) -> None:
    """Missing workspace .env is a configuration error."""
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert f"✗ .env config: .env missing; {_CONFIG_HINT}" in result.output
    assert "⚠ Provider reachability:" in result.output


def test_doctor_accepts_process_env_without_dotenv(tmp_path: Path, monkeypatch) -> None:
    """Process-level provider configuration is valid without a workspace .env."""
    _write_knowledge(tmp_path)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-1234567890")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-test")
    monkeypatch.delenv("RB_HOST_RUNNER", raising=False)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
        _mock_provider_ok() as provider,
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ process env config:" in result.output
    assert "OPENAI_API_KEY=configured" in result.output
    assert "sk-t" not in result.output and "7890" not in result.output
    provider.assert_not_called()


def test_doctor_expands_home_relative_and_preserves_other_workspace_paths(
    tmp_path: Path, monkeypatch
) -> None:
    """rb doctor expands ~/demo and keeps relative and absolute paths consistent offline."""
    fake_home = tmp_path / "home"
    fake_cwd = tmp_path / "cwd"
    home_proj = fake_home / "demo"
    rel_proj = fake_cwd / "rel-proj"
    abs_proj = tmp_path / "abs-proj"
    for proj in (home_proj, rel_proj, abs_proj):
        _write_knowledge(proj)
        _write_env(proj)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.chdir(fake_cwd)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
        _mock_provider_ok() as provider,
    ):
        home_result = runner.invoke(app, ["doctor", "--workspace", "~/demo"])
        rel_result = runner.invoke(app, ["doctor", "--workspace", "rel-proj"])
        abs_result = runner.invoke(app, ["doctor", "--workspace", str(abs_proj)])

    for result in (home_result, rel_result, abs_result):
        assert result.exit_code == 0, result.output
        assert "✓ .env config:" in result.output
        assert "--check-provider" in result.output
        assert "Knowledge base health:" in result.output
    assert not (fake_cwd / "~").exists()
    provider.assert_not_called()


def test_doctor_accepts_generic_host_runner(tmp_path: Path, monkeypatch) -> None:
    """A generic host runner with a command needs no OpenAI-compatible config."""
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "claude -p --add-dir {workspace}")

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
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

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        f"✗ process env config: missing RB_HOST_COMMAND for RB_HOST_RUNNER=generic; {_CONFIG_HINT}"
        in result.output
    )
    assert (
        "⚠ Provider reachability: provider not checked (missing RB_HOST_COMMAND"
        in result.output
    )


def test_doctor_reports_missing_engine(tmp_path: Path, monkeypatch) -> None:
    """Doctor reports a configuration error when no engine path is available."""
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with (
        patch("shutil.which", return_value=None),
        patch("rb_cli.commands.doctor_cmd.find_spec", return_value=None),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
        _mock_provider_ok(),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "✗ Engine install: not found; install:" in result.output


def test_doctor_reports_stale_knowledge(tmp_path: Path, monkeypatch) -> None:
    """Doctor reports stale knowledge when .last_refresh_sha is behind HEAD."""
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL", "RB_HOST_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(3)),
        _mock_provider_ok(),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "⚠ Knowledge base health:" in result.output
    assert "3 commit(s) behind HEAD" in result.output


@pytest.mark.parametrize(
    ("relation", "expected_detail", "expected_prefix"),
    [
        ("current", "0 commit(s) behind HEAD", "✓"),
        ("ancestor", "2 commit(s) behind HEAD", "⚠"),
        ("newer", "knowledge from newer commit", "⚠"),
        ("divergent", "knowledge from divergent commit", "⚠"),
    ],
)
def test_legacy_refresh_sha_only_healthy_at_head(
    tmp_path: Path, relation: str, expected_detail: str, expected_prefix: str
) -> None:
    """Legacy freshness distinguishes exact, ancestor, newer, and divergent commits."""
    from rb_cli.commands.doctor_knowledge import _knowledge_health

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, text=True, encoding="utf-8", errors="replace"
        ).strip()

    def commit(message: str) -> str:
        (tmp_path / "app.py").write_text(message, encoding="utf-8")
        git("add", "app.py")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    first = commit("first")
    second = commit("second")
    third = commit("third")
    if relation == "current":
        git("checkout", "-q", third)
        refreshed = third
    elif relation == "ancestor":
        git("checkout", "-q", third)
        refreshed = first
    elif relation == "newer":
        git("checkout", "-q", second)
        refreshed = third
    else:
        git("checkout", "-q", "-b", "side", second)
        refreshed = commit("side")
        git("checkout", "-q", "main")

    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    (tmp_path / ".repobrain" / ".last_refresh_sha").write_text(
        refreshed + "\n", encoding="utf-8"
    )

    prefix, detail = _knowledge_health(tmp_path)
    assert prefix == expected_prefix
    assert expected_detail in detail

    with patch("shutil.which", return_value="/usr/local/bin/rb-ask"):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    assert f"{expected_prefix} Knowledge base health:" in result.output
    assert expected_detail in result.output


def test_versioned_doctor_follows_checked_out_commit(tmp_path: Path, monkeypatch) -> None:
    """Doctor uses an older exact generation, not the last-refreshed branch."""
    pytest.importorskip("repobrain_engine")
    from rb_cli.commands.doctor_knowledge import _active_knowledge_root, _git_commit_lag
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub.incremental import build_workspace_snapshot, save_snapshot
    from repobrain_engine.hub.refresh_lifecycle import generation_config
    from repobrain_engine.hub.storage import (
        atomic_write_json,
        atomic_write_text,
        create_generation,
        promote_generation,
    )

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True, encoding="utf-8", errors="replace").strip()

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


@pytest.mark.parametrize("condition", ["current", "damaged", "null-records", "invalid-row", "old-cache", "stale", "dirty"])
def test_doctor_scan_only_generation(tmp_path: Path, monkeypatch, condition: str) -> None:
    pytest.importorskip("repobrain_engine")
    from repobrain_engine.hub.project_pipeline import refresh_project
    from repobrain_engine.hub.storage import active_generation_root

    def git(*args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("config", "commit.gpgsign", "false")
    git("config", "core.hooksPath", str(tmp_path / ".git" / "no-hooks"))
    (tmp_path / "app.py").write_text("def value(): return 7\n", encoding="utf-8")
    git("add", "app.py")
    git("commit", "-qm", "Add example")
    monkeypatch.delenv("RB_REFRESH_SCAN_ONLY", raising=False)

    refreshed = refresh_project(tmp_path, scan_only=True)
    assert not refreshed["partial"], refreshed
    assert refreshed["repos"][0]["scan_only"] is True

    if condition == "damaged":
        root = active_generation_root(tmp_path)
        assert root is not None
        (root / "snapshot.json").write_text("{}", encoding="utf-8")
    elif condition in {"null-records", "invalid-row", "old-cache"}:
        import json

        root = active_generation_root(tmp_path)
        assert root is not None
        snapshot_path = root / "snapshot.json"
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        cache = snapshot["context_index"]
        if condition == "invalid-row":
            cache["records"]["app.py"] = [{"kind": "not-a-contract"}]
        else:
            cache["records"] = None
        if condition == "old-cache":
            cache["version"] = -1
        snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
    elif condition == "stale":
        git("commit", "--allow-empty", "-qm", "Advance HEAD")
    elif condition == "dirty":
        (tmp_path / "app.py").write_text("def value(): return 8\n", encoding="utf-8")

    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-placeholder")
    monkeypatch.setenv("OPENAI_MODEL", "test")
    with _mock_provider_ok():
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0, result.exception
    if condition in {"current", "old-cache"}:
        assert "✓ Knowledge base health: scan-only index matches current commit" in result.output
        assert "rb context" in result.output
        assert "no model-generated documents" in result.output
    elif condition == "dirty":
        assert "⚠ Knowledge base health: scan-only index matches current commit" in result.output
        assert "working tree has uncommitted changes" in result.output
    else:
        assert "⚠ Knowledge base health:" in result.output
        assert "scan-only index matches current commit" not in result.output


def test_knowledge_health_without_installed_engine(tmp_path: Path) -> None:
    from rb_cli.commands.doctor_knowledge import _knowledge_health

    control = tmp_path / ".repobrain"
    control.mkdir()
    (control / "current.json").write_text("{}", encoding="utf-8")

    def import_without_engine(name, *args, **kwargs):
        if name.startswith("repobrain_engine"):
            raise ImportError("No module named repobrain_engine")
        return _ORIGINAL_IMPORT(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=import_without_engine):
        prefix, message = _knowledge_health(tmp_path)

    assert prefix == "⚠"
    assert "scan-only index matches current commit" not in message
# ── User-level runner defaults (~/.config/repobrain/.env) ──────────


def _write_user_defaults(home: Path, text: str) -> None:
    config = home / ".config" / "repobrain"
    config.mkdir(parents=True, exist_ok=True)
    (config / ".env").write_text(text, encoding="utf-8")


def _clear_config_env(monkeypatch) -> None:
    for key in (
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_MODEL",
        "RB_HOST_RUNNER",
        "RB_HOST_COMMAND",
    ):
        monkeypatch.delenv(key, raising=False)


def test_doctor_reports_user_default_runner(
    tmp_path: Path, monkeypatch, isolated_home: Path
) -> None:
    """A fresh checkout reports the user-level runner default as its config."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    _write_knowledge(tmp_path)
    _clear_config_env(monkeypatch)

    def which(name, *args, **kwargs):
        return {"rb-ask": "/usr/local/bin/rb-ask", "codex": "/usr/local/bin/codex"}.get(name)

    def run(cmd, **kwargs):
        if cmd and cmd[0] == "/usr/local/bin/codex":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return _git_run_with_lag(0)(cmd, **kwargs)

    with (
        patch("shutil.which", side_effect=which),
        patch("subprocess.run", side_effect=run),
    ):
        result = runner.invoke(
            app, ["doctor", "--workspace", str(tmp_path), "--check-provider"]
        )

    assert result.exit_code == 0
    assert "✓ user config: RB_HOST_RUNNER=codex" in result.output
    assert "✓ Provider reachability: codex host runner login status ok" in result.output


def test_doctor_project_env_beats_user_default(
    tmp_path: Path, monkeypatch, isolated_home: Path
) -> None:
    """A project's own .env runner wins over the user-level default."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    _write_knowledge(tmp_path)
    (tmp_path / ".env").write_text(
        "RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=cli {prompt_file}\n", encoding="utf-8"
    )
    _clear_config_env(monkeypatch)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ .env config: RB_HOST_RUNNER=generic" in result.output
    assert "⚠ Provider reachability: generic host runner is not checked" in result.output


def test_doctor_process_env_beats_user_default(
    tmp_path: Path, monkeypatch, isolated_home: Path
) -> None:
    """The process environment wins over the user-level default."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    _write_knowledge(tmp_path)
    for key in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "OPENAI_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "cli {prompt_file}")

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ process env config: RB_HOST_RUNNER=generic" in result.output


def test_doctor_user_default_respects_explicit_api_backend(
    tmp_path: Path, monkeypatch, isolated_home: Path
) -> None:
    """A user runner default must not take over an API-backend project."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    _write_env(tmp_path)
    _write_knowledge(tmp_path)
    _clear_config_env(monkeypatch)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
        _mock_provider_ok(),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 0
    assert "✓ .env config:" in result.output
    assert "RB_HOST_RUNNER=codex" not in result.output


def test_doctor_user_default_generic_still_requires_command(
    tmp_path: Path, monkeypatch, isolated_home: Path
) -> None:
    """A generic user default without a command keeps the existing error."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=generic\n")
    _write_knowledge(tmp_path)
    _clear_config_env(monkeypatch)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert (
        f"✗ user config: missing RB_HOST_COMMAND for RB_HOST_RUNNER=generic; {_CONFIG_HINT}"
        in result.output
    )


def test_doctor_user_file_scope_is_runner_keys_only(
    tmp_path: Path, monkeypatch, isolated_home: Path
) -> None:
    """Keys outside the runner pair are ignored, keeping current behavior."""
    _write_user_defaults(
        isolated_home,
        "OPENAI_API_KEY=sk-hush\nRB_HOST_MODEL=some-model\n",
    )
    _write_knowledge(tmp_path)
    _clear_config_env(monkeypatch)

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert f"✗ .env config: .env missing; {_CONFIG_HINT}" in result.output
    assert "sk-hush" not in result.output


# ── The doctor and the engine must resolve the same runner (#142) ──────────


def _engine_resolution(workspace: Path) -> tuple[str, str]:
    """Resolve the runner exactly the way the engine does, for comparison."""
    pytest.importorskip("repobrain_engine")
    from repobrain_engine.config import get_settings, use_workspace_settings

    with use_workspace_settings(workspace):
        settings = get_settings()
        return settings.RB_HOST_RUNNER, settings.RB_HOST_COMMAND


def _doctor_resolution(workspace: Path) -> tuple[str, str]:
    """Resolve the runner exactly the way `rb doctor` does."""
    from rb_cli.doctor_provider import load_workspace_env

    _, values, _applied = load_workspace_env(workspace)
    return values.get("RB_HOST_RUNNER", ""), values.get("RB_HOST_COMMAND", "")


@pytest.mark.parametrize(
    ("case", "process_env", "project_env", "user_env"),
    [
        pytest.param(
            "explicitly empty RB_HOST_RUNNER in the process env",
            {"RB_HOST_RUNNER": ""},
            None,
            "RB_HOST_RUNNER=codex\n",
            id="empty-process-runner",
        ),
        pytest.param(
            "lowercase rb_host_runner in the project .env",
            None,
            "rb_host_runner=generic\n",
            "RB_HOST_RUNNER=codex\n",
            id="lowercase-project-runner",
        ),
        pytest.param(
            "explicitly empty RB_HOST_COMMAND in the process env",
            {"RB_HOST_COMMAND": ""},
            "RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=cli {prompt_file}\n",
            "RB_HOST_COMMAND=other --prompt {prompt_file}\n",
            id="empty-process-command",
        ),
        pytest.param(
            "export RB_HOST_RUNNER=generic in the project .env",
            None,
            "export RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=demo\n",
            "RB_HOST_RUNNER=codex\nRB_HOST_COMMAND=other\n",
            id="export-prefix-project-runner",
        ),
        pytest.param(
            "inline # comment on RB_HOST_RUNNER in the project .env",
            None,
            "RB_HOST_RUNNER=generic # local\nRB_HOST_COMMAND=demo\n",
            "RB_HOST_RUNNER=codex\nRB_HOST_COMMAND=other\n",
            id="inline-comment-project-runner",
        ),
        pytest.param(
            "whitespace-only OPENAI_API_KEY in the project .env",
            None,
            'OPENAI_API_KEY="   "\n',
            "RB_HOST_RUNNER=codex\nRB_HOST_COMMAND=other\n",
            id="whitespace-project-api-key",
        ),
        pytest.param(
            "whitespace-only OPENAI_BASE_URL in the project .env",
            None,
            'OPENAI_BASE_URL="   "\n',
            "RB_HOST_RUNNER=codex\nRB_HOST_COMMAND=other\n",
            id="whitespace-project-base-url",
        ),
    ],
)
def test_doctor_resolves_the_runner_exactly_like_the_engine(
    tmp_path: Path,
    monkeypatch,
    isolated_home: Path,
    case: str,
    process_env: dict[str, str] | None,
    project_env: str | None,
    user_env: str,
) -> None:
    """The cases where doctor and engine used to disagree (#142).

    An explicitly empty value from the process env or the project .env must
    stay empty — not fall back to the user default — a lowercase project key
    must resolve like pydantic's case-insensitive match, an empty
    RB_HOST_COMMAND from the process env must clear the project's command,
    the project .env must be parsed with python-dotenv semantics, so an
    ``export`` prefix or an inline ``#`` comment on the runner resolves the
    same generic runner in doctor as in the engine instead of falling back
    to the user default or keeping the comment in the value, and a
    whitespace-only OPENAI_API_KEY or OPENAI_BASE_URL is no configured
    backend — the engine strips both values before testing them, so the
    doctor must apply the user default on its side too.
    """
    _clear_config_env(monkeypatch)
    _write_user_defaults(isolated_home, user_env)
    if project_env is not None:
        (tmp_path / ".env").write_text(project_env, encoding="utf-8")
    for key, value in (process_env or {}).items():
        monkeypatch.setenv(key, value)

    assert _doctor_resolution(tmp_path) == _engine_resolution(tmp_path), case


def test_an_explicitly_empty_runner_does_not_report_the_user_default(
    tmp_path: Path, monkeypatch, isolated_home: Path
) -> None:
    """`RB_HOST_RUNNER=` in the process env keeps the runner unset end to end.

    Doctor used to fall back to the user default and report codex as ready;
    it must agree with the engine that the runner is empty and no host
    runner is configured.
    """
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    _write_knowledge(tmp_path)
    _clear_config_env(monkeypatch)
    monkeypatch.setenv("RB_HOST_RUNNER", "")

    with (
        patch("shutil.which", return_value="/usr/local/bin/rb-ask"),
        patch("subprocess.run", side_effect=_git_run_with_lag(0)),
    ):
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])

    assert result.exit_code == 1
    assert "✓ user config: RB_HOST_RUNNER=codex" not in result.output
    assert "codex host runner" not in result.output



def _doctor_output(workspace: Path, encoding: str) -> tuple[int, bytes]:
    import os
    import sys

    env = {**os.environ, "PYTHONIOENCODING": encoding}
    result = subprocess.run(
        [sys.executable, "-m", "rb_cli.cli", "doctor", "--workspace", str(workspace)],
        capture_output=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert b"UnicodeEncodeError" not in result.stderr, result.stderr
    return result.returncode, result.stdout


def test_doctor_report_is_complete_in_a_legacy_output_encoding(tmp_path):
    """A caller that asks for cp1252 gets the whole report in cp1252."""
    code, utf8 = _doctor_output(tmp_path, "utf-8")
    legacy_code, legacy = _doctor_output(tmp_path, "cp1252")

    report = utf8.decode("utf-8")
    # The engine line may legitimately be "✗ Engine install:" (CLI-only install).
    assert "Engine install:" in report
    assert report.rstrip().splitlines()[-1].startswith("✓ Log location:")
    # Same report, exit status and engine result; only the marks cp1252 lacks differ.
    assert legacy_code == code
    assert legacy.decode("cp1252") == report.translate(
        {ord(mark): "?" for mark in "✓✗⚠"}
    )


def test_doctor_writes_utf8_when_redirected_to_an_ansi_code_page(monkeypatch):
    """Windows gives redirected output the ANSI code page unless the caller chose one."""
    import io
    import sys

    from rb_cli.commands import doctor_cmd

    streams = []
    for name in ("stdout", "stderr"):
        stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        monkeypatch.setattr(sys, name, stream)
        streams.append(stream)

    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    doctor_cmd._prepare_report_output()
    for stream in streams:
        print("✓ ✗ ⚠ done", file=stream)
        stream.flush()
        assert stream.buffer.getvalue().decode("utf-8").splitlines() == [
            "✓ ✗ ⚠ done"
        ]
