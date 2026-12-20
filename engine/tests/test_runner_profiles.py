"""Tests for named host-runner profiles used by ``rb-ask --profile``."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repobrain_engine.config import reset_settings
from repobrain_engine.hub.runner_profiles import (
    PROFILES_PATH_ENV,
    RunnerProfile,
    RunnerProfileError,
    apply_profile,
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


def test_apply_profile_sets_only_mentioned_fields() -> None:
    from repobrain_engine.config import Settings

    target = Settings(PROJECT_ROOT="/tmp/profile-apply")
    target.RB_HOST_RUNNER = "codex"
    target.RB_HOST_MODEL = "keep-me"
    target.RB_HOST_TIMEOUT_SECONDS = 600.0

    applied = apply_profile(
        RunnerProfile(name="agy", values={"runner": "generic", "timeout_seconds": 90.0}),
        target,
    )

    assert applied == ["RB_HOST_RUNNER", "RB_HOST_TIMEOUT_SECONDS"]
    assert target.RB_HOST_RUNNER == "generic"
    assert target.RB_HOST_TIMEOUT_SECONDS == 90.0
    assert target.RB_HOST_MODEL == "keep-me"


def _capture_ask_settings(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Replace the ask pipeline with a recorder of the settings it would read."""

    from repobrain_engine import _cli_entry
    from repobrain_engine.config import settings

    seen: list[dict[str, object]] = []

    def _fake_pipeline(workspace: Path, question: str) -> str:
        seen.append(
            {
                "runner": settings.RB_HOST_RUNNER,
                "model": settings.RB_HOST_MODEL,
                "command": settings.RB_HOST_COMMAND,
                "output_mode": settings.RB_HOST_OUTPUT_MODE,
                "timeout": settings.RB_HOST_TIMEOUT_SECONDS,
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
    from repobrain_engine.config import settings

    monkeypatch.setenv(PROFILES_PATH_ENV, str(tmp_path / "unused.json"))
    settings.RB_HOST_RUNNER = "codex"
    settings.RB_HOST_MODEL = "configured-model"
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
    from repobrain_engine.config import settings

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
    settings.RB_HOST_RUNNER = "codex"
    settings.RB_HOST_MODEL = "configured-model"
    seen = _capture_ask_settings(monkeypatch)

    _cli_entry.ask_main(["Where is auth?", "--profile", "agy", "--workspace", str(tmp_path)])

    assert seen[0]["runner"] == "generic"
    assert seen[0]["command"] == "agy exec --prompt {prompt_file}"
    assert seen[0]["output_mode"] == "stdout"
    assert seen[0]["model"] == "configured-model"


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
