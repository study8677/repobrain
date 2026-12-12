"""Tests for user-level host-runner defaults."""
from pathlib import Path

from repobrain_engine.config import (
    Settings,
    get_settings,
    read_user_runner_defaults,
    use_workspace_settings,
)

CLEARED_KEYS = (
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "RB_HOST_RUNNER",
    "RB_HOST_COMMAND",
)


def _write_user_config(monkeypatch, tmp_path: Path, text: str) -> Path:
    config_home = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    path = config_home / "repobrain" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _clear_env(monkeypatch) -> None:
    for key in CLEARED_KEYS:
        monkeypatch.delenv(key, raising=False)


def _settings(workspace: Path) -> Settings:
    return Settings(PROJECT_ROOT=str(workspace), _env_file=str(workspace / ".env"))


def test_user_runner_default_applies_without_project_env(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _clear_env(monkeypatch)
    _write_user_config(monkeypatch, tmp_path, "RB_HOST_RUNNER=codex\n")

    settings = _settings(workspace)

    assert settings.RB_HOST_RUNNER == "codex"
    assert not (workspace / ".env").exists()


def test_missing_user_config_keeps_empty_runner(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _clear_env(monkeypatch)

    assert read_user_runner_defaults() == {}
    assert _settings(workspace).RB_HOST_RUNNER == ""


def test_project_env_overrides_user_default(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _clear_env(monkeypatch)
    _write_user_config(monkeypatch, tmp_path, "RB_HOST_RUNNER=codex\n")
    (workspace / ".env").write_text(
        "RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=my-cli {prompt_file}\n",
        encoding="utf-8",
    )

    settings = _settings(workspace)

    assert settings.RB_HOST_RUNNER == "generic"
    assert settings.RB_HOST_COMMAND == "my-cli {prompt_file}"


def test_process_env_overrides_project_env_and_user_default(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _clear_env(monkeypatch)
    _write_user_config(monkeypatch, tmp_path, "RB_HOST_RUNNER=codex\n")
    (workspace / ".env").write_text(
        "RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=project-cli\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    monkeypatch.setenv("RB_HOST_COMMAND", "process-cli")

    settings = _settings(workspace)

    assert settings.RB_HOST_RUNNER == "codex"
    assert settings.RB_HOST_COMMAND == "process-cli"


def test_user_default_does_not_take_over_api_backend(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _clear_env(monkeypatch)
    _write_user_config(monkeypatch, tmp_path, "RB_HOST_RUNNER=codex\n")
    (workspace / ".env").write_text("OPENAI_API_KEY=sk-test\n", encoding="utf-8")

    settings = _settings(workspace)

    assert settings.OPENAI_API_KEY == "sk-test"
    assert settings.RB_HOST_RUNNER == ""


def test_user_config_only_reads_runner_keys(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _clear_env(monkeypatch)
    _write_user_config(
        monkeypatch,
        tmp_path,
        "OPENAI_API_KEY=sk-user\nOPENAI_BASE_URL=https://user.example/v1\n"
        "RB_HOST_RUNNER=codex\nRB_HOST_COMMAND=user-cli\n",
    )

    settings = _settings(workspace)

    assert settings.OPENAI_API_KEY == ""
    assert settings.OPENAI_BASE_URL == ""
    assert settings.RB_HOST_RUNNER == "codex"
    assert settings.RB_HOST_COMMAND == "user-cli"


def test_workspace_switch_does_not_leak_settings(tmp_path, monkeypatch):
    workspace_a = tmp_path / "a"
    workspace_b = tmp_path / "b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    _clear_env(monkeypatch)
    _write_user_config(monkeypatch, tmp_path, "RB_HOST_RUNNER=codex\n")
    (workspace_b / ".env").write_text(
        "RB_HOST_RUNNER=generic\nRB_HOST_COMMAND=workspace-b-cli\n",
        encoding="utf-8",
    )

    with use_workspace_settings(workspace_a):
        assert get_settings().RB_HOST_RUNNER == "codex"
    with use_workspace_settings(workspace_b):
        assert get_settings().RB_HOST_RUNNER == "generic"
        assert get_settings().RB_HOST_COMMAND == "workspace-b-cli"
    with use_workspace_settings(workspace_a):
        assert get_settings().RB_HOST_RUNNER == "codex"

    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "process-override")
    with use_workspace_settings(workspace_a):
        assert get_settings().RB_HOST_RUNNER == "generic"
        assert get_settings().RB_HOST_COMMAND == "process-override"
