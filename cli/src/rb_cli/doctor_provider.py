"""Local provider diagnostics for CLI-only and engine installations."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

_FIELDS = {
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "OPENAI_API_KEY",
    "OPENAI_MODEL",
    "RB_HOST_RUNNER",
    "RB_HOST_COMMAND",
    "RB_HOST_OUTPUT_MODE",
    "RB_REFRESH_SCAN_ONLY",
}


def _provider_values(source: Mapping[str, str | None]) -> dict[str, str]:
    values = {
        key.upper(): value
        for key, value in source.items()
        if key.upper() in _FIELDS and value is not None
    }
    # Resolve aliases per source so a process override also wins over .env.
    if "OPENAI_API_BASE" in values:
        alias = values.pop("OPENAI_API_BASE")
        if not values.get("OPENAI_BASE_URL", "").strip():
            values["OPENAI_BASE_URL"] = alias
    return values


def read_user_env_defaults(home: Path | None = None) -> dict[str, str]:
    """Read only the runner defaults from ~/.config/repobrain/.env."""
    path = (home or Path.home()) / ".config" / "repobrain" / ".env"
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key in ("RB_HOST_RUNNER", "RB_HOST_COMMAND") and value:
            values[key] = value
    return values


def load_workspace_env(workspace: Path) -> tuple[bool, dict[str, str], set[str]]:
    """Use the engine's dotenv syntax, process overrides, and user runner defaults."""
    path = workspace / ".env"
    exists = path.is_file()
    values = _provider_values(dotenv_values(path, encoding="utf-8")) if exists else {}
    values.update(_provider_values(os.environ))
    user_applied: set[str] = set()
    if not (
        values.get("OPENAI_BASE_URL", "").strip()
        or values.get("OPENAI_API_KEY", "").strip()
    ):
        user_values = read_user_env_defaults()
        for key in ("RB_HOST_RUNNER", "RB_HOST_COMMAND"):
            if key in values:
                continue
            if user_values.get(key):
                values[key] = user_values[key]
                user_applied.add(key)
    return exists, values, user_applied


def configuration_source(
    exists: bool,
    values: dict[str, str],
    user_applied: set[str] | None = None,
) -> str:
    """Describe which layer supplied the effective provider values."""
    if (
        user_applied
        and values.get("RB_HOST_RUNNER", "").strip()
        and "RB_HOST_RUNNER" in user_applied
    ):
        return "user"
    overrides = _provider_values(os.environ)
    if not exists or (values and values.keys() <= overrides.keys()):
        return "process env"
    return ".env + process env" if overrides else ".env"


@dataclass(frozen=True)
class Routes:
    """Safe display labels only. Never copy credentials or commands here."""

    ask: str
    refresh: str
    problem: str = ""


def validate_engine_settings(workspace: Path) -> None:
    """Check all settings offline with the same sources as a workspace request."""
    from pydantic import ValidationError
    from repobrain_engine.config import use_workspace_settings

    try:
        with use_workspace_settings(workspace):
            return
    except ValidationError as exc:
        fields = sorted({str(issue["loc"][0]) for issue in exc.errors(include_input=False) if issue["loc"]})
        raise ValueError("Invalid engine settings: " + ", ".join(fields)) from None


def provider_routes(values: dict[str, str]) -> Routes:
    """Ask honors an explicit runner. Model-backed refresh prefers the API."""
    host = values.get("RB_HOST_RUNNER", "").strip().lower()
    api = bool(
        values.get("OPENAI_BASE_URL", "").strip()
        or values.get("OPENAI_API_KEY", "").strip()
    )
    scan = values.get("RB_REFRESH_SCAN_ONLY", "false").lower()
    problem = ""
    if host and host not in {"codex", "generic"}:
        host = "invalid"
        problem = "unsupported RB_HOST_RUNNER (expected codex or generic)"
    if host == "generic":
        command = values.get("RB_HOST_COMMAND", "")
        try:
            if not shlex.split(command):
                problem = "missing RB_HOST_COMMAND for RB_HOST_RUNNER=generic"
        except ValueError:
            problem = "invalid quoting in RB_HOST_COMMAND"
        if values.get("RB_HOST_OUTPUT_MODE", "").strip().lower() not in {"", "file", "stdout"}:
            problem = "invalid RB_HOST_OUTPUT_MODE (expected file or stdout)"
    ask = host or ("api" if api else "unconfigured")
    refresh = "api" if api else ask
    if scan in {"1", "true", "yes", "on", "y", "t"}:
        refresh = "scan-only"
    elif scan not in {"0", "false", "no", "off", "n", "f"}:
        problem = "invalid RB_REFRESH_SCAN_ONLY"
    return Routes(ask, refresh, problem)


def _probe_codex() -> tuple[str, str]:
    executable = shutil.which("codex")
    if not executable:
        return "⚠", "codex CLI not found on PATH"
    try:
        result = subprocess.run(
            [executable, "login", "status"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "⚠", f"codex login status failed ({type(exc).__name__})"
    if result.returncode:
        return "⚠", f"codex login status exited {result.returncode}"
    return "✓", "codex host runner login status ok"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs) -> None:
        """Let urllib report the original redirect as an HTTP error."""
        return


def _probe_api(workspace: Path, values: dict[str, str]) -> tuple[str, str]:
    """Probe only the explicitly selected destination. Never echo URLs or errors."""
    url = values.get("OPENAI_BASE_URL", "")
    key = values.get("OPENAI_API_KEY", "")
    process = _provider_values(os.environ)
    if url and key and ("OPENAI_API_KEY" in process) != ("OPENAI_BASE_URL" in process):
        return "⚠", "provider not checked because API key and URL have different sources"
    # A workspace file must not interpolate a process secret into a probe URL or key.
    path = workspace / ".env"
    if path.is_file():
        raw = _provider_values(dotenv_values(path, encoding="utf-8", interpolate=False))
        for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
            if name not in process and raw.get(name) != values.get(name):
                return "⚠", "provider not checked because the URL or key is interpolated or changed"
    base = url or "https://api.openai.com/v1"
    try:
        parts = urlsplit(base)
        local = parts.hostname in {"127.0.0.1", "localhost", "::1"}
        if (
            not parts.hostname
            or parts.username is not None
            or parts.query
            or parts.fragment
            or (parts.scheme != "https" and not (parts.scheme == "http" and local))
            or "\\" in base
            or any(c.isspace() for c in base)
        ):
            return (
                "⚠",
                "provider not checked: use HTTPS or loopback HTTP without URL credentials, query or fragment",
            )
        req = urllib.request.Request(base.rstrip("/") + "/models", method="GET")
        if key:
            req.add_unredirected_header("Authorization", f"Bearer {key}")
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=5):
            return "✓", "GET /models ok"
    except urllib.error.HTTPError as exc:
        exc.close()
        return "⚠", f"GET /models failed (HTTP {exc.code})"
    except (HTTPException, OSError, ValueError) as exc:
        return "⚠", f"GET /models failed ({type(exc).__name__})"


def check_provider(
    workspace: Path,
    values: dict[str, str],
    routes: Routes,
    *,
    enabled: bool,
) -> tuple[str, str]:
    """Only probe the ask target on explicit request, never run generic commands."""
    if routes.problem:
        return "⚠", f"provider not checked ({routes.problem})"
    if routes.ask == "generic":
        return "⚠", "generic host runner is not checked"
    if routes.ask == "unconfigured":
        return "⚠", "no ask provider configured"
    if not enabled:
        return "⚠", "offline by default. Use --check-provider to probe the ask provider"
    if routes.ask == "codex":
        return _probe_codex()
    return _probe_api(workspace, values)
