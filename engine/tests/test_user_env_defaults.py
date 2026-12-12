"""User-level runner defaults from ~/.config/repobrain/.env.

Covers the precedence chain (process environment → project .env → user
defaults), the explicit-API-backend guard, and that settings do not leak
between workspaces in one process.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from repobrain_engine.config import (
    get_settings,
    read_user_env_defaults,
    reset_settings,
    use_workspace_settings,
)

_RUNNER_KEYS = ("RB_HOST_RUNNER", "RB_HOST_COMMAND", "OPENAI_BASE_URL", "OPENAI_API_KEY")


@pytest.fixture(autouse=True)
def _clean_process_env(monkeypatch):
    """Run each test without inherited configuration."""
    for key in (*_RUNNER_KEYS, "WORKSPACE_PATH"):
        monkeypatch.delenv(key, raising=False)
    reset_settings()
    yield
    reset_settings()


def _write_user_defaults(home: Path, text: str) -> None:
    config = home / ".config" / "repobrain"
    config.mkdir(parents=True, exist_ok=True)
    (config / ".env").write_text(text, encoding="utf-8")


def test_read_user_env_defaults_honors_only_runner_keys(tmp_path: Path) -> None:
    """Keys outside RB_HOST_RUNNER / RB_HOST_COMMAND are ignored."""
    home = tmp_path / "elsewhere"
    home.mkdir()
    _write_user_defaults(
        home,
        "\n".join(
            [
                "# personal defaults",
                "OPENAI_API_KEY=sk-hush",
                "RB_HOST_MODEL=some-model",
                "RB_HOST_RUNNER=codex",
                "RB_HOST_COMMAND='cli --prompt {prompt_file}'",
            ]
        )
        + "\n",
    )
    assert read_user_env_defaults(home) == {
        "RB_HOST_RUNNER": "codex",
        "RB_HOST_COMMAND": "cli --prompt {prompt_file}",
    }


def test_user_default_applies_in_a_fresh_workspace(tmp_path: Path, isolated_home: Path) -> None:
    """A checkout without its own .env resolves the user's runner."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    workspace = tmp_path / "a"
    workspace.mkdir()
    with use_workspace_settings(workspace):
        assert get_settings().RB_HOST_RUNNER == "codex"


def test_project_env_beats_user_default(tmp_path: Path, isolated_home: Path) -> None:
    """A project's own .env wins, back and forth without leaking."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    a = tmp_path / "a"
    a.mkdir()
    b = tmp_path / "b"
    b.mkdir()
    (b / ".env").write_text(
        "RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=cli {prompt_file}\n", encoding="utf-8"
    )
    with use_workspace_settings(a):
        assert get_settings().RB_HOST_RUNNER == "codex"
    with use_workspace_settings(b):
        settings = get_settings()
        assert settings.RB_HOST_RUNNER == "generic"
        assert settings.RB_HOST_COMMAND == "cli {prompt_file}"
    with use_workspace_settings(a):
        assert get_settings().RB_HOST_RUNNER == "codex"


def test_get_settings_follows_the_workspace_path(tmp_path: Path, isolated_home: Path, monkeypatch) -> None:
    """The lazy global resolves the same runner per workspace, A → B → A."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    a = tmp_path / "a"
    a.mkdir()
    b = tmp_path / "b"
    b.mkdir()
    (b / ".env").write_text(
        "RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=cli {prompt_file}\n", encoding="utf-8"
    )
    for workspace, runner in ((a, "codex"), (b, "generic"), (a, "codex")):
        monkeypatch.setenv("WORKSPACE_PATH", str(workspace))
        reset_settings()
        assert get_settings().RB_HOST_RUNNER == runner


def test_process_env_beats_user_default(isolated_home: Path, monkeypatch) -> None:
    """The process environment has the highest precedence."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "cli {prompt_file}")
    assert get_settings().RB_HOST_RUNNER == "generic"


def test_explicit_api_backend_is_not_taken_over(tmp_path: Path, isolated_home: Path) -> None:
    """A project with an explicit API backend keeps its own backend."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    workspace = tmp_path / "api-project"
    workspace.mkdir()
    (workspace / ".env").write_text(
        "OPENAI_BASE_URL=https://api.example.test/v1\nOPENAI_API_KEY=sk-test\n",
        encoding="utf-8",
    )
    with use_workspace_settings(workspace):
        settings = get_settings()
        assert settings.RB_HOST_RUNNER == ""
        assert settings.OPENAI_BASE_URL == "https://api.example.test/v1"


def test_missing_user_file_keeps_current_behavior(tmp_path: Path, isolated_home: Path) -> None:
    """Without a user defaults file nothing changes."""
    workspace = tmp_path / "fresh"
    workspace.mkdir()
    with use_workspace_settings(workspace):
        settings = get_settings()
        assert settings.RB_HOST_RUNNER == ""
        assert settings.RB_HOST_COMMAND == ""


def test_project_empty_runner_value_is_explicit(tmp_path: Path, isolated_home: Path) -> None:
    """An explicitly empty project value is a choice, not a gap to fill."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=codex\n")
    workspace = tmp_path / "explicit-empty"
    workspace.mkdir()
    (workspace / ".env").write_text("RB_HOST_RUNNER=\n", encoding="utf-8")
    with use_workspace_settings(workspace):
        assert get_settings().RB_HOST_RUNNER == ""


def test_generic_without_command_still_needs_a_command(tmp_path: Path, isolated_home: Path) -> None:
    """A user default of generic without a command surfaces no command."""
    _write_user_defaults(isolated_home, "RB_HOST_RUNNER=generic\n")
    workspace = tmp_path / "needs-command"
    workspace.mkdir()
    with use_workspace_settings(workspace):
        settings = get_settings()
        assert settings.RB_HOST_RUNNER == "generic"
        assert settings.RB_HOST_COMMAND == ""
