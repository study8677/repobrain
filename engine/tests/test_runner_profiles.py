"""Tests for named host-runner profiles used by ``rb-ask --profile``."""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from repobrain_engine.config import reset_settings
from repobrain_engine.hub.runner_profiles import (
    PROFILES_PATH_ENV,
    RunnerProfile,
    RunnerProfileError,
    get_profile,
    load_runner_profiles,
    profiles_path,
)


def _write_profiles(tmp_path: Path, payload: object) -> Path:
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_load_runner_profiles_reads_named_settings(tmp_path: Path) -> None:
    path = _write_profiles(
        tmp_path,
        {
            "codex": {"runner": "codex", "model": "gpt-5.3-codex-spark"},
            "agy": {
                "runner": "generic",
                "command": "agy exec --prompt {prompt_file}",
                "output_mode": "stdout",
                "timeout_seconds": 120,
            },
        },
    )

    profiles = load_runner_profiles(path)

    assert sorted(profiles) == ["agy", "codex"]
    assert profiles["codex"].values == {"runner": "codex", "model": "gpt-5.3-codex-spark"}
    assert profiles["agy"].values["output_mode"] == "stdout"
    assert profiles["agy"].values["timeout_seconds"] == 120.0


def test_profiles_path_prefers_explicit_then_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PROFILES_PATH_ENV, str(tmp_path / "from-env.json"))

    assert profiles_path() == tmp_path / "from-env.json"
    assert profiles_path(tmp_path / "explicit.json") == tmp_path / "explicit.json"


def test_get_profile_reports_available_names(tmp_path: Path) -> None:
    path = _write_profiles(tmp_path, {"codex": {"runner": "codex"}})

    with pytest.raises(RunnerProfileError) as excinfo:
        get_profile("agy", path)

    message = str(excinfo.value)
    assert "agy" in message
    assert "codex" in message
    assert str(path) in message


def test_missing_profile_file_names_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "absent.json"

    with pytest.raises(RunnerProfileError) as excinfo:
        load_runner_profiles(missing)

    assert str(missing) in str(excinfo.value)
    assert PROFILES_PATH_ENV in str(excinfo.value)


def test_invalid_json_names_the_file_and_position(tmp_path: Path) -> None:
    path = tmp_path / "broken.json"
    path.write_text('{"codex": {"runner": "codex"},}', encoding="utf-8")

    with pytest.raises(RunnerProfileError) as excinfo:
        load_runner_profiles(path)

    message = str(excinfo.value)
    assert str(path) in message
    assert "line" in message


def test_unknown_field_is_rejected_with_allowed_fields(tmp_path: Path) -> None:
    path = _write_profiles(tmp_path, {"codex": {"runner": "codex", "modle": "typo"}})

    with pytest.raises(RunnerProfileError) as excinfo:
        load_runner_profiles(path)

    message = str(excinfo.value)
    assert "modle" in message
    assert "max_context_chars" in message


def test_empty_profile_is_rejected(tmp_path: Path) -> None:
    path = _write_profiles(tmp_path, {"codex": {}})

    with pytest.raises(RunnerProfileError):
        load_runner_profiles(path)


def test_negative_timeout_is_rejected(tmp_path: Path) -> None:
    path = _write_profiles(tmp_path, {"codex": {"runner": "codex", "timeout_seconds": -1}})

    with pytest.raises(RunnerProfileError) as excinfo:
        load_runner_profiles(path)

    assert "timeout_seconds" in str(excinfo.value)


def test_settings_with_profile_copies_without_mutating_the_source() -> None:
    from repobrain_engine.config import Settings
    from repobrain_engine.hub.runner_profiles import settings_with_profile

    base = Settings(PROJECT_ROOT="/tmp/profile-apply")
    base.RB_HOST_RUNNER = "codex"
    base.RB_HOST_MODEL = "keep-me"
    base.RB_HOST_TIMEOUT_SECONDS = 600.0

    resolved = settings_with_profile(
        RunnerProfile(name="agy", values={"runner": "generic", "timeout_seconds": 90.0}),
        base,
    )

    assert resolved is not base
    assert resolved.RB_HOST_RUNNER == "generic"
    assert resolved.RB_HOST_TIMEOUT_SECONDS == 90.0
    assert resolved.RB_HOST_MODEL == "keep-me"
    # The settings the refresh path reads are untouched.
    assert base.RB_HOST_RUNNER == "codex"
    assert base.RB_HOST_TIMEOUT_SECONDS == 600.0


def _capture_ask_settings(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Replace the ask pipeline with a recorder of the settings it would read."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import settings

    seen: list[dict[str, object]] = []

    def _fake_pipeline(workspace: Path, question: str, runner_settings=None) -> str:
        effective = runner_settings if runner_settings is not None else settings
        seen.append(
            {
                "runner": effective.RB_HOST_RUNNER,
                "model": effective.RB_HOST_MODEL,
                "command": effective.RB_HOST_COMMAND,
                "output_mode": effective.RB_HOST_OUTPUT_MODE,
                "timeout": effective.RB_HOST_TIMEOUT_SECONDS,
            }
        )
        return "answer"

    monkeypatch.setattr(_cli_entry, "_run_ask_pipeline", _fake_pipeline)
    return seen


@pytest.fixture(autouse=True)
def _restore_settings() -> None:
    """Keep the cached settings instance from leaking between tests."""

    reset_settings()
    yield
    reset_settings()


def test_ask_main_without_profile_keeps_configured_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repobrain_engine import _cli_entry
    from repobrain_engine.config import reset_settings

    monkeypatch.setenv(PROFILES_PATH_ENV, str(tmp_path / "unused.json"))
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    monkeypatch.setenv("RB_HOST_MODEL", "configured-model")
    reset_settings()
    seen = _capture_ask_settings(monkeypatch)

    _cli_entry.ask_main(["Where is auth?", "--workspace", str(tmp_path)])

    assert seen == [
        {
            "runner": "codex",
            "model": "configured-model",
            "command": "",
            "output_mode": "file",
            "timeout": 600.0,
        }
    ]


def test_ask_main_with_profile_applies_runner_for_one_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from repobrain_engine import _cli_entry
    from repobrain_engine.config import reset_settings

    path = _write_profiles(
        tmp_path,
        {
            "agy": {
                "runner": "generic",
                "command": "agy exec --prompt {prompt_file}",
                "output_mode": "stdout",
            }
        },
    )
    monkeypatch.setenv(PROFILES_PATH_ENV, str(path))
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    monkeypatch.setenv("RB_HOST_MODEL", "configured-model")
    reset_settings()
    seen = _capture_ask_settings(monkeypatch)

    _cli_entry.ask_main(["Where is auth?", "--profile", "agy", "--workspace", str(tmp_path)])

    assert seen[0]["runner"] == "generic"
    assert seen[0]["command"] == "agy exec --prompt {prompt_file}"
    assert seen[0]["output_mode"] == "stdout"
    assert seen[0]["model"] == "configured-model"


def test_project_answer_with_profile_applies_runner_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--project answers must see the --profile runner, not the configured default."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import get_settings, reset_settings
    from repobrain_engine.hub import host_runner

    path = _write_profiles(
        tmp_path,
        {
            "agy": {
                "runner": "generic",
                "command": "agy exec --prompt {prompt_file}",
                "output_mode": "stdout",
            }
        },
    )
    monkeypatch.setenv(PROFILES_PATH_ENV, str(path))
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    monkeypatch.setenv("RB_HOST_MODEL", "configured-model")
    reset_settings()

    seen: list[dict[str, object]] = []

    def _fake_project_answer(workspace: Path, question: str, project: str, repos) -> tuple:
        effective = get_settings()
        seen.append(
            {
                "runner": effective.RB_HOST_RUNNER,
                "command": effective.RB_HOST_COMMAND,
            }
        )
        return "answer", False

    def _fail_default_backend(*args: object, **kwargs: object) -> None:
        raise AssertionError("the default host runner backend was called")

    monkeypatch.setattr(
        "repobrain_engine.hub.task_context.project_answer", _fake_project_answer
    )
    monkeypatch.setattr(host_runner, "run_host_runner", _fail_default_backend)

    _cli_entry.ask_main(
        [
            "Where is auth?",
            "--project",
            str(tmp_path / "manifest.json"),
            "--profile",
            "agy",
            "--workspace",
            str(tmp_path),
        ]
    )

    assert seen == [{"runner": "generic", "command": "agy exec --prompt {prompt_file}"}]


def test_ask_main_with_unknown_profile_exits_with_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from repobrain_engine import _cli_entry

    path = _write_profiles(tmp_path, {"codex": {"runner": "codex"}})
    monkeypatch.setenv(PROFILES_PATH_ENV, str(path))

    with pytest.raises(SystemExit) as excinfo:
        _cli_entry.ask_main(["Where is auth?", "--profile", "agy", "--workspace", str(tmp_path)])

    assert excinfo.value.code == 1
    assert "agy" in capsys.readouterr().err


# --- Generation selection and isolation regressions -------------------------


def _git(workspace: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=workspace, text=True).strip()


@pytest.fixture
def ask_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit_workspace):
    """A committed workspace whose host-runner settings come from the environment."""

    from repobrain_engine.config import reset_settings

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def value():\n    return 0\n")
    commit_workspace(tmp_path)
    _git(tmp_path, "config", "core.hooksPath", str(tmp_path / ".git" / "no-hooks"))
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "test-runner {output_file}")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    reset_settings()
    yield tmp_path
    reset_settings()


@pytest.fixture
def publish_generations(monkeypatch: pytest.MonkeyPatch):
    """Replace the refresh worker so each refresh publishes a real generation."""

    from repobrain_engine.hub import refresh_pipeline as refresh_mod
    from repobrain_engine.hub.contracts import RefreshStatus
    from repobrain_engine.hub.incremental import build_workspace_snapshot
    from repobrain_engine.hub.storage import atomic_write_text, knowledge_root

    async def build(workspace, *, resume=False):
        head = _git(workspace, "rev-parse", "HEAD")
        root = knowledge_root(workspace)
        snapshot = build_workspace_snapshot(workspace, head)
        for group in snapshot["groups"].values():
            atomic_write_text(root / group["artifact_path"], f"# Knowledge for {head}\n")
        atomic_write_text(root / "map.md", f"# Map for {head}\n")
        return RefreshStatus(
            refresh_run_id="fixture",
            overall_status="success",
            head_sha=head,
            stages={"module_docs": "success"},
        )

    monkeypatch.setattr(refresh_mod, "_refresh_pipeline_into_generation", build)


def _record_answered_generation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record which published generation each ask answers from."""

    from repobrain_engine.hub import ask_pipeline as ask_mod
    from repobrain_engine.hub.storage import knowledge_root

    seen: list[str] = []

    async def answer(workspace, question):
        seen.append(knowledge_root(workspace).name)
        return "answer"

    monkeypatch.setattr(ask_mod, "_ask_selected_generation", answer)
    return seen


def test_profiles_read_the_generation_published_with_workspace_settings(
    ask_project: Path,
    publish_generations: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex, AGY and the default all answer from the same published generation.

    Two generations exist for one commit: the one the workspace settings
    describe, and a later one built with a different runner command. The reader
    prefers an exact settings match, so a profiled call must still select the
    generation that matches the unchanged workspace settings.
    """

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import refresh_pipeline as refresh_mod
    from repobrain_engine.hub.storage import read_current_pointer

    asyncio.run(refresh_mod.refresh_pipeline(ask_project, full=True))
    configured = read_current_pointer(ask_project)

    monkeypatch.setenv("RB_HOST_COMMAND", "other-runner {output_file}")
    reset_settings()
    asyncio.run(refresh_mod.refresh_pipeline(ask_project, full=True))
    later = read_current_pointer(ask_project)
    assert later["generation"] != configured["generation"]

    # The workspace settings are the ones the first generation was built with.
    monkeypatch.setenv("RB_HOST_COMMAND", "test-runner {output_file}")
    reset_settings()

    profiles = _write_profiles(
        ask_project,
        {
            "codex": {"runner": "codex", "model": "gpt-5.3-codex-spark"},
            "agy": {
                "runner": "generic",
                "command": "agy exec --prompt {prompt_file}",
                "output_mode": "stdout",
            },
        },
    )
    monkeypatch.setenv(PROFILES_PATH_ENV, str(profiles))
    seen = _record_answered_generation(monkeypatch)

    _cli_entry.ask_main(["Where is auth?", "--workspace", str(ask_project)])
    _cli_entry.ask_main(
        ["Where is auth?", "--profile", "codex", "--workspace", str(ask_project)]
    )
    _cli_entry.ask_main(
        ["Where is auth?", "--profile", "agy", "--workspace", str(ask_project)]
    )
    _cli_entry.ask_main(["Where is auth?", "--workspace", str(ask_project)])

    assert seen == [configured["generation"]] * 4


def test_back_to_back_calls_keep_the_configured_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profiled call must not leave its runner behind for the next call."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import get_settings, reset_settings

    path = _write_profiles(
        tmp_path,
        {
            "agy": {
                "runner": "generic",
                "command": "agy exec --prompt {prompt_file}",
                "output_mode": "stdout",
            }
        },
    )
    monkeypatch.setenv(PROFILES_PATH_ENV, str(path))
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    monkeypatch.setenv("RB_HOST_MODEL", "configured-model")
    reset_settings()
    seen = _capture_ask_settings(monkeypatch)

    _cli_entry.ask_main(["Where is auth?", "--workspace", str(tmp_path)])
    _cli_entry.ask_main(
        ["Where is auth?", "--profile", "agy", "--workspace", str(tmp_path)]
    )
    _cli_entry.ask_main(["Where is auth?", "--workspace", str(tmp_path)])

    assert [entry["runner"] for entry in seen] == ["codex", "generic", "codex"]
    assert [entry["output_mode"] for entry in seen] == ["file", "stdout", "file"]
    assert get_settings().RB_HOST_RUNNER == "codex"


def test_concurrent_profile_calls_keep_their_own_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two simultaneous calls resolve their own runner without sharing state."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import get_settings, settings

    path = _write_profiles(
        tmp_path,
        {
            "codex": {"runner": "codex", "model": "gpt-5.3-codex-spark"},
            "agy": {
                "runner": "generic",
                "command": "agy exec --prompt {prompt_file}",
                "output_mode": "stdout",
            },
        },
    )
    monkeypatch.setenv(PROFILES_PATH_ENV, str(path))
    settings.RB_HOST_RUNNER = "default-runner"

    seen: list[tuple[str, str]] = []
    barrier = threading.Barrier(2, timeout=10)

    def fake_pipeline(workspace, question, runner_settings=None):
        effective = runner_settings if runner_settings is not None else get_settings()
        barrier.wait()
        time.sleep(0.05)
        seen.append((effective.RB_HOST_RUNNER, effective.RB_HOST_OUTPUT_MODE))
        return "answer"

    monkeypatch.setattr(_cli_entry, "_run_ask_pipeline", fake_pipeline)

    threads = [
        threading.Thread(
            target=_cli_entry.ask_main,
            args=(["Where is auth?", "--profile", name, "--workspace", str(tmp_path)],),
        )
        for name in ("codex", "agy")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(seen) == [("codex", "file"), ("generic", "stdout")]
    assert get_settings().RB_HOST_RUNNER == "default-runner"


def _record_backends(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record any dispatch to the host-runner or the provider backend."""

    from repobrain_engine.hub import ask_pipeline as ask_mod
    from repobrain_engine.hub.ask_result import as_answer

    calls: list[str] = []

    async def host_runner(workspace, question, settings):
        calls.append("host")
        return as_answer("host answer")

    async def provider(workspace, question):
        calls.append("api")
        return as_answer("api answer")

    monkeypatch.setattr(ask_mod, "_ask_with_host_runner", host_runner)
    monkeypatch.setattr(ask_mod, "_ask_pipeline_once", provider)
    return calls


def test_generic_profile_without_command_is_rejected() -> None:
    from repobrain_engine.config import Settings
    from repobrain_engine.hub.runner_profiles import (
        settings_with_profile,
        validate_profile_settings,
    )

    base = Settings(PROJECT_ROOT="/tmp/profile-validate")
    base.RB_HOST_RUNNER = ""
    base.RB_HOST_COMMAND = ""
    resolved = settings_with_profile(RunnerProfile(name="agy", values={"runner": "generic"}), base)

    with pytest.raises(RunnerProfileError) as excinfo:
        validate_profile_settings(RunnerProfile(name="agy", values={"runner": "generic"}), resolved)

    assert "agy" in str(excinfo.value)
    assert "command" in str(excinfo.value)


def test_generic_profile_must_name_its_own_command() -> None:
    """A generic profile cannot borrow the workspace command."""

    from repobrain_engine.config import Settings
    from repobrain_engine.hub.runner_profiles import (
        settings_with_profile,
        validate_profile_settings,
    )

    base = Settings(PROJECT_ROOT="/tmp/profile-validate")
    base.RB_HOST_RUNNER = "codex"
    base.RB_HOST_COMMAND = "workspace-cli --prompt {prompt_file}"
    profile = RunnerProfile(name="agy", values={"runner": "generic"})
    resolved = settings_with_profile(profile, base)

    with pytest.raises(RunnerProfileError) as excinfo:
        validate_profile_settings(profile, resolved)

    message = str(excinfo.value)
    assert "agy" in message
    assert "not inherited" in message


def test_generic_profile_with_a_workspace_command_never_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A populated workspace command is not a substitute for the profile's own."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import reset_settings

    path = _write_profiles(tmp_path, {"agy": {"runner": "generic"}})
    monkeypatch.setenv(PROFILES_PATH_ENV, str(path))
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "workspace-cli --prompt {prompt_file}")
    reset_settings()
    calls = _record_backends(monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        _cli_entry.ask_main(
            ["Where is auth?", "--profile", "agy", "--workspace", str(tmp_path)]
        )

    assert excinfo.value.code == 1
    assert calls == []
    message = capsys.readouterr().err
    assert "agy" in message
    assert "not inherited" in message


def test_incomplete_profile_returns_an_error_without_calling_a_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An explicitly selected profile never falls through to the API backend."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import reset_settings

    path = _write_profiles(tmp_path, {"codex": {"model": "gpt-5.3-codex-spark"}})
    monkeypatch.setenv(PROFILES_PATH_ENV, str(path))
    monkeypatch.setenv("RB_HOST_RUNNER", "")
    monkeypatch.setenv("RB_HOST_COMMAND", "")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-used")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    reset_settings()
    calls = _record_backends(monkeypatch)

    with pytest.raises(SystemExit) as excinfo:
        _cli_entry.ask_main(
            ["Where is auth?", "--profile", "codex", "--workspace", str(tmp_path)]
        )

    assert excinfo.value.code == 1
    assert calls == []
    message = capsys.readouterr().err
    assert "codex" in message
    assert "runner" in message


def test_unprofiled_call_keeps_the_workspace_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a profile the workspace command is still what runs."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import reset_settings

    monkeypatch.setenv(PROFILES_PATH_ENV, str(tmp_path / "unused.json"))
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "workspace-cli --prompt {prompt_file}")
    reset_settings()
    seen = _capture_ask_settings(monkeypatch)

    _cli_entry.ask_main(["Where is auth?", "--workspace", str(tmp_path)])

    assert seen[0]["runner"] == "generic"
    assert seen[0]["command"] == "workspace-cli --prompt {prompt_file}"


def test_unprofiled_call_still_uses_the_configured_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The validation only applies to an explicitly selected profile."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import reset_settings

    monkeypatch.setenv("RB_HOST_RUNNER", "")
    monkeypatch.setenv("RB_HOST_COMMAND", "")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-used")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    reset_settings()
    calls = _record_backends(monkeypatch)

    _cli_entry.ask_main(["Where is auth?", "--workspace", str(tmp_path)])

    assert calls == ["api"]
