"""Shared utility helpers for the Hub package.

Centralises small helper functions that were previously duplicated across
scanner, ask_tools, host_runner, mcp_server, retrieval_graph, and pipelines.
"""
from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal, overload

from repobrain_engine.hub._constants import SKIP_DIRS

# ---------------------------------------------------------------------------
# Environment-variable helpers
# ---------------------------------------------------------------------------

def env_int(name: str, default: int, *, minimum: int) -> int:
    """Read an integer environment variable with fallback and lower bound."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, value)


def concurrency_limit(name: str, default: int) -> int:
    """Honor process overrides and the active workspace's validated settings."""
    from repobrain_engine.config import get_settings

    raw = os.environ.get(name)
    if raw is None:
        return getattr(get_settings(), name, default)
    try:
        count = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a positive integer.") from None
    if count < 1:
        raise ValueError(f"{name} must be a positive integer.")
    return count


def api_concurrency() -> int:
    """Reject invalid concurrency before a task can wait on an empty semaphore."""
    return concurrency_limit("RB_API_CONCURRENCY", 5)


def env_float(name: str, default: float, *, minimum: float) -> float:
    """Read a float environment variable with fallback and lower bound."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(minimum, value)


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

def is_safe_path(workspace: Path, target: Path) -> bool:
    """Return True if *target* is inside *workspace* (no traversal)."""
    try:
        target.resolve().relative_to(workspace.resolve())
        return True
    except ValueError:
        return False


def should_skip_dir(name: str) -> bool:
    """Return True if a directory name matches the global skip list."""
    return name in SKIP_DIRS or name.endswith(".egg-info")


_refresh_inputs: ContextVar[frozenset[Path] | None] = ContextVar("rb_refresh_inputs", default=None)


@contextmanager
def committed_inputs(root: Path, names: Iterable[str]) -> Iterator[None]:
    """Pin the allowed filenames for scan, grouping and model preparation together."""
    token = _refresh_inputs.set(frozenset(root / name for name in names))
    try:
        yield
    finally:
        _refresh_inputs.reset(token)


def scan_file_allowed(path: Path) -> bool:
    """Ad hoc scans can read ordinary files. A refresh uses only its selected tree."""
    allowed = _refresh_inputs.get()
    return (allowed is None or path in allowed) and not path.is_symlink()


# ---------------------------------------------------------------------------
# UTF-8 subprocess helper for Git
# ---------------------------------------------------------------------------

@overload
def run_git(
    args: Sequence[str], *, cwd: Path | str, timeout: float | None = 15.0, binary: Literal[False] = False,
) -> subprocess.CompletedProcess[str]: ...


@overload
def run_git(
    args: Sequence[str], *, cwd: Path | str, timeout: float | None = 15.0, binary: Literal[True],
) -> subprocess.CompletedProcess[bytes]: ...


def run_git(
    args: Sequence[str],
    *,
    cwd: Path | str,
    timeout: float | None = 15.0,
    binary: bool = False,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Decode Git output as UTF-8 by default. Preserve exact blobs and NUL-delimited paths in binary mode.

    Non-ASCII paths come back as written, not as quoted octal escapes.
    """
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=not binary,
        encoding=None if binary else "utf-8",
        errors=None if binary else "replace",
        check=False,
        timeout=timeout,
    )


def worktree_is_dirty(root: Path) -> bool:
    """Report staged, unstaged, and untracked changes outside tool metadata."""
    status = run_git(
        [
            "--no-optional-locks",
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            ".",
            ":(exclude).repobrain",
            ":(exclude).repobrain/**",
        ],
        cwd=root,
    )
    if status.returncode:
        raise RuntimeError(
            redact_secrets(status.stderr.strip() or "Could not inspect worktree.")
        )
    return bool(status.stdout.strip())


# ---------------------------------------------------------------------------
# Secret redaction (single source of truth)
# ---------------------------------------------------------------------------

_SECRET_PATTERNS = (
    # Quoted source/config assignments may contain whitespace or punctuation.
    (
        re.compile(
            r"""(?i)(\b[\w-]*(?:api[_-]?key|token|secret|password|pass|authorization)["']?\s*[:=]\s*)"""
            r"""(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')"""
        ),
        r"\1<redacted>",
    ),
    (
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|TOKEN|SECRET|PASSWORD|PASS))\s*=\s*([^\s,;]+)"
        ),
        r"\1=<redacted>",
    ),
    (
        re.compile(r"(?i)(Authorization\s*:\s*)(?:Bearer\s+)?([^\s,;]+)"),
        r"\1<redacted>",
    ),
    (re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]+)"), "Bearer <redacted>"),
    (re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9._-]{6,}"), "sk-<redacted>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{6,}"), "AIza<redacted>"),
)
_ENV_SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def redact_secrets(value: object) -> str:
    """Redact known secret environment values first, then common credential patterns."""
    from repobrain_engine.config import loaded_api_key

    from ._providers import current_provider_override

    text = str(value)
    override = current_provider_override()
    credentials = {loaded_api_key(), override.api_key if override else ""}
    env_secrets = sorted(
        {
            env_val
            for key, env_val in os.environ.items()
            if env_val
            and len(env_val) >= 4
            and any(marker in key.upper() for marker in _ENV_SECRET_MARKERS)
        } | {secret for secret in credentials if secret},
        key=len,
        reverse=True,
    )
    for secret in env_secrets:
        text = text.replace(secret, "<redacted>")
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text
