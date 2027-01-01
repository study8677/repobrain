"""Shared utility helpers for the Hub package.

Centralises small helper functions that were previously duplicated across
scanner, ask_tools, host_runner, mcp_server, retrieval_graph, and pipelines.
"""
from __future__ import annotations

import codecs
import os
import re
import stat
import subprocess
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal, overload

from repobrain_engine.hub._constants import SKIP_DIRS, SOURCE_CODE_EXTS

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


def linked_directory(path: Path) -> bool:
    """Also prune Windows junctions on Python versions without Path.is_junction."""
    if os.name != "nt":
        return path.is_symlink()
    return bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


# Keep whitespace and Unicode line/record separators, which can occur in text.
_NON_TEXT = re.compile(rb"[\x00-\x08\x0e-\x1b\x7f]")
MAX_SOURCE_BYTES = 2 * 1024 * 1024


def is_source_text(chunks: Iterable[bytes]) -> bool:
    """Check the entire input, retaining BOMs and original line endings."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        for data in chunks:
            if _NON_TEXT.search(data):
                return False
            decoder.decode(data)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def read_source_bytes(
    root: Path, path: Path, limit: int, *, first_line_pattern: re.Pattern[bytes] | None = None,
) -> bytes | None:
    """Read a bounded regular file, optionally screening its first line before reading the rest."""
    def open_file(name: str, flags: int) -> int:
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        return None
    target = path.resolve(strict=True)
    if not target.is_relative_to(root) and not target.is_relative_to(root.resolve()):
        return None
    with open(target, "rb", opener=open_file) as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            return None
        head_size = min(info.st_size + 1, 2048)
        if first_line_pattern is None:
            head = stream.read(head_size)
        else:
            head = stream.readline(head_size)
            # A truncated interpreter name must never count as a complete token.
            if len(head) < info.st_size and not head.endswith(b"\n"):
                return None
            if not first_line_pattern.match(head):
                return None
        if b"\0" in head:
            return None
        data = head + stream.read(info.st_size + 1 - len(head))
    if len(data) != info.st_size or b"\0" in data:
        return None
    if path.suffix.lower() in SOURCE_CODE_EXTS and not is_source_text((data,)):
        return None
    return data


_refresh_inputs: ContextVar[frozenset[Path] | None] = ContextVar("rb_refresh_inputs", default=None)


@contextmanager
def committed_inputs(root: Path, names: Iterable[str]) -> Iterator[None]:
    """Pin the allowed filenames for scan, grouping and model preparation together."""
    from ._semantic_cache import semantic_scope

    token = _refresh_inputs.set(frozenset(root / name for name in names))
    try:
        with semantic_scope(root):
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
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]: ...


def run_git(
    args: Sequence[str],
    *,
    cwd: Path | str,
    timeout: float | None = 15.0,
    binary: bool = False,
    input_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    """Decode Git output as UTF-8 by default. Preserve exact blobs and NUL-delimited paths in binary mode.

    Non-ASCII paths come back as written, not as quoted octal escapes.
    """
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        # subprocess.run creates a private pipe when given input. Never inherit MCP stdin.
        stdin=subprocess.DEVNULL if input_bytes is None else None,
        input=input_bytes,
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
_ENV_SECRET_MARKERS = re.compile("KEY|TOKEN|SECRET|PASSWORD")


def redact_secrets(value: object) -> str:
    """Redact known secret environment values first, then common credential patterns."""
    text = str(value)
    return batch_redactor()(text)


def batch_redactor() -> Callable[[str], str]:
    """Capture credentials for one synchronous batch of fields. Never cache across calls."""
    from repobrain_engine.config import loaded_api_key

    from ._providers import current_provider_override

    override = current_provider_override()
    credentials = {loaded_api_key(), override.api_key if override else ""}
    env_secrets = sorted(
        {
            env_val
            for key in os.environ
            if _ENV_SECRET_MARKERS.search(key.upper())
            and (env_val := os.environ.get(key)) and len(env_val) >= 4
        } | {secret for secret in credentials if secret},
        key=len,
        reverse=True,
    )

    def redact(text: str) -> str:
        for secret in env_secrets:
            if secret not in text:
                continue
            # Short environment defaults like "root" also occur in field names.
            if len(secret) < 8 and secret not in credentials and re.fullmatch(r"\w+", secret):
                text = re.sub(rf"\b{re.escape(secret)}\b", "<redacted>", text)
            else:
                text = text.replace(secret, "<redacted>")
        for pattern, replacement in _SECRET_PATTERNS:
            text = pattern.sub(replacement, text)
        return text

    return redact
