"""Named host-runner profiles for ``rb-ask``.

A profile bundles the existing ``RB_HOST_*`` settings under a name so a single
``rb-ask`` call can use a different local runner (for example ``codex`` for one
question and ``agy`` for the next) without editing the project ``.env`` that
scheduled refreshes read.

Profiles live in a user-owned JSON file:

.. code-block:: json

    {
      "codex": {"runner": "codex", "model": "gpt-5.3-codex-spark"},
      "agy": {
        "runner": "generic",
        "command": "agy exec --prompt {prompt_file}",
        "output_mode": "stdout"
      }
    }

The file path defaults to ``~/.config/repobrain/profiles.json`` and can be
overridden with ``RB_RUNNER_PROFILES``. Profiles only select a local runner
that is already installed and logged in; the file holds no credentials.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from repobrain_engine.config import Settings

PROFILES_PATH_ENV = "RB_RUNNER_PROFILES"
DEFAULT_PROFILES_PATH = Path("~/.config/repobrain/profiles.json")

#: Profile field -> ``Settings`` attribute it overrides for one invocation.
PROFILE_FIELDS: Mapping[str, str] = {
    "runner": "RB_HOST_RUNNER",
    "model": "RB_HOST_MODEL",
    "command": "RB_HOST_COMMAND",
    "output_mode": "RB_HOST_OUTPUT_MODE",
    "timeout_seconds": "RB_HOST_TIMEOUT_SECONDS",
    "max_context_chars": "RB_HOST_MAX_CONTEXT_CHARS",
}

_STRING_FIELDS = ("runner", "model", "command", "output_mode")


class RunnerProfileError(ValueError):
    """Raised when a profile file or a requested profile is unusable."""


@dataclass(frozen=True)
class RunnerProfile:
    """One named bundle of host-runner settings."""

    name: str
    values: Mapping[str, Any]


def profiles_path(path: str | os.PathLike[str] | None = None) -> Path:
    """Return the profile file path, honouring ``RB_RUNNER_PROFILES``.

    Args:
        path: Explicit path that wins over the environment and the default.

    Returns:
        Absolute path to the profile file.
    """

    if path is not None:
        return Path(path).expanduser()
    configured = os.environ.get(PROFILES_PATH_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    return DEFAULT_PROFILES_PATH.expanduser()


def _validate_value(profile_name: str, field: str, value: Any, source: Path) -> Any:
    """Validate one profile field and return its coerced value."""

    if field in _STRING_FIELDS:
        if not isinstance(value, str):
            raise RunnerProfileError(
                f"Profile {profile_name!r} in {source}: {field!r} must be a string."
            )
        return value.strip()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RunnerProfileError(
            f"Profile {profile_name!r} in {source}: {field!r} must be a number."
        )
    if value <= 0:
        raise RunnerProfileError(
            f"Profile {profile_name!r} in {source}: {field!r} must be greater than 0."
        )
    if field == "max_context_chars":
        if int(value) != value:
            raise RunnerProfileError(
                f"Profile {profile_name!r} in {source}: 'max_context_chars' must be a whole number."
            )
        return int(value)
    return float(value)


def load_runner_profiles(path: str | os.PathLike[str] | None = None) -> dict[str, RunnerProfile]:
    """Load every named profile from the profile file.

    Args:
        path: Optional explicit profile file path.

    Returns:
        Mapping of profile name to :class:`RunnerProfile`.

    Raises:
        RunnerProfileError: If the file is missing, unreadable, not valid JSON,
            or contains a malformed profile.
    """

    source = profiles_path(path)
    try:
        text = source.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RunnerProfileError(
            f"Runner profile file not found: {source}. Create it, or set "
            f"{PROFILES_PATH_ENV} to the file that holds your profiles."
        ) from exc
    except OSError as exc:
        raise RunnerProfileError(f"Could not read runner profile file {source}: {exc}") from exc

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RunnerProfileError(
            f"Runner profile file {source} is not valid JSON: {exc.msg} "
            f"(line {exc.lineno}, column {exc.colno})."
        ) from exc

    if not isinstance(raw, dict):
        raise RunnerProfileError(
            f"Runner profile file {source} must contain a JSON object mapping "
            f"profile names to settings, e.g. "
            f'{{"codex": {{"runner": "codex"}}}}.'
        )

    profiles: dict[str, RunnerProfile] = {}
    allowed = ", ".join(sorted(PROFILE_FIELDS))
    for name, settings_map in raw.items():
        if not isinstance(settings_map, dict):
            raise RunnerProfileError(
                f"Profile {name!r} in {source} must be a JSON object; "
                f"allowed fields: {allowed}."
            )
        unknown = sorted(set(settings_map) - set(PROFILE_FIELDS))
        if unknown:
            raise RunnerProfileError(
                f"Profile {name!r} in {source} has unknown field(s): "
                f"{', '.join(unknown)}. Allowed fields: {allowed}."
            )
        if not settings_map:
            raise RunnerProfileError(
                f"Profile {name!r} in {source} sets no settings; "
                f"give at least one of: {allowed}."
            )
        values = {
            field: _validate_value(name, field, value, source)
            for field, value in settings_map.items()
        }
        profiles[name] = RunnerProfile(name=name, values=values)
    return profiles


def get_profile(
    name: str,
    path: str | os.PathLike[str] | None = None,
) -> RunnerProfile:
    """Return one profile by name.

    Args:
        name: Profile name requested on the command line.
        path: Optional explicit profile file path.

    Returns:
        The matching :class:`RunnerProfile`.

    Raises:
        RunnerProfileError: If the file cannot be read or the name is absent.
    """

    profiles = load_runner_profiles(path)
    profile = profiles.get(name)
    if profile is not None:
        return profile
    source = profiles_path(path)
    if profiles:
        available = ", ".join(sorted(profiles))
        raise RunnerProfileError(
            f"Unknown runner profile {name!r}. Available profiles in {source}: {available}."
        )
    raise RunnerProfileError(f"No runner profiles defined in {source}.")


def validate_profile_settings(profile: RunnerProfile, resolved: Settings) -> None:
    """Reject a selected profile that cannot answer through a host runner.

    A profile is an explicit request to answer with a named local runner. If the
    resolved settings name no supported runner, or name the generic runner with
    no command, the ask would silently fall through to the configured API
    backend instead. A profile that selects the generic runner must also name
    its own ``command``: inheriting the workspace ``RB_HOST_COMMAND`` would run
    a command the profile never chose. This check runs before any backend is
    invoked.

    Args:
        profile: Profile selected on the command line.
        resolved: Settings returned by :func:`settings_with_profile`.

    Raises:
        RunnerProfileError: If the resolved settings cannot drive a host runner.
    """

    from repobrain_engine.hub.host_runner import (
        SUPPORTED_HOST_RUNNERS,
        normalize_host_runner_name,
    )

    supported = ", ".join(sorted(SUPPORTED_HOST_RUNNERS))
    runner = normalize_host_runner_name(getattr(resolved, "RB_HOST_RUNNER", ""))
    if not runner:
        raise RunnerProfileError(
            f"Runner profile {profile.name!r} does not select a host runner, and the "
            f"configured settings do not set one. Add \"runner\" to the profile "
            f"(supported: {supported}), or run rb-ask without --profile."
        )
    if runner not in SUPPORTED_HOST_RUNNERS:
        raise RunnerProfileError(
            f"Runner profile {profile.name!r} resolves to the unsupported runner "
            f"{runner!r}. Supported values: {supported}."
        )
    if runner == "generic":
        own_command = str(profile.values.get("command") or "").strip()
        if not own_command:
            raise RunnerProfileError(
                f"Runner profile {profile.name!r} selects the generic runner but does not "
                f"set its own \"command\". The workspace RB_HOST_COMMAND is not inherited by "
                f"a profile that selects the generic runner. Add \"command\" to the profile, "
                f"for example \"agy exec --prompt {{prompt_file}}\"."
            )
    command = str(getattr(resolved, "RB_HOST_COMMAND", "") or "").strip()
    if runner == "generic" and not command:
        raise RunnerProfileError(
            f"Runner profile {profile.name!r} uses the generic runner but sets no "
            f"command. Add \"command\" to the profile, for example "
            f"\"agy exec --prompt {{prompt_file}}\"."
        )


def settings_with_profile(
    profile: RunnerProfile,
    base: Settings | None = None,
) -> Settings:
    """Return a copy of the current settings with the profile applied.

    The copy is request-local: the cached CLI settings are never mutated, so a
    profiled call cannot change the defaults read by a later call in the same
    interpreter, by a concurrent call, or by ``rb-refresh``.

    Args:
        profile: Profile to apply.
        base: Settings to copy; defaults to the current settings.

    Returns:
        A new :class:`repobrain_engine.config.Settings` carrying the profile's
        overrides and the configured values for every other field. The one
        exception is a profile that selects the generic runner: it must name its
        own ``command``, which :func:`validate_profile_settings` enforces.
    """

    from repobrain_engine.config import get_settings

    source = base if base is not None else get_settings()
    overrides = {PROFILE_FIELDS[field]: value for field, value in profile.values.items()}
    return source.model_copy(update=overrides)
