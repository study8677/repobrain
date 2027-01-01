"""Read bounded workspace files and coordinate snapshots and writes with OS locks."""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Event
from typing import TypeVar

from .._utils import is_safe_path
from ..storage import _release_lease_lock, _win_lock_file, control_root
from .models import LOCK_FILENAME, MAX_STORE_BYTES, LivingKnowledgeError

logger = logging.getLogger(__name__)


def _safe_control_path(root: Path, *parts: str, directory: bool = False) -> Path:
    """Only ordinary files beneath real workspace control directories are allowed."""
    control = control_root(root)
    path = control.joinpath(*parts)
    if not path.is_relative_to(control) or ".." in path.parts:
        raise LivingKnowledgeError(f"Invalid control path: {path}")
    current = root
    existing_dir = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        mode = info.st_mode
        if stat.S_ISLNK(mode) or (os.name == "nt" and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT):
            raise LivingKnowledgeError(f"Refusing symlink at {current}")
        if current != path or directory:
            if not stat.S_ISDIR(mode):
                raise LivingKnowledgeError(f"Expected a directory at {current}")
            existing_dir = current
        elif not stat.S_ISREG(mode):
            raise LivingKnowledgeError(f"Expected a regular file at {path}")
    # Resolve only existing directories. Windows realpath can retain a different
    # drive prefix if the lock file appears between its final-path lookups.
    if not is_safe_path(root, existing_dir):
        raise LivingKnowledgeError(f"Control path escapes the workspace: {path}")
    return path


def _read_control_bytes(path: Path) -> bytes:
    """Read a validated control path without blocking on a FIFO or trusting its size."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise LivingKnowledgeError(f"Expected a regular file at {path}")
        if info.st_size > MAX_STORE_BYTES:
            raise LivingKnowledgeError(f"{path} exceeds MAX_STORE_BYTES={MAX_STORE_BYTES}")
        data = stream.read(MAX_STORE_BYTES + 1)
    if len(data) > MAX_STORE_BYTES:
        raise LivingKnowledgeError(f"{path} exceeds MAX_STORE_BYTES={MAX_STORE_BYTES}")
    if b"\x00" in data:
        raise LivingKnowledgeError(f"{path} contains a NUL byte")
    return data


def _control_text(root: Path, name: str) -> str:
    path = _safe_control_path(root, name)
    try:
        return _read_control_bytes(path).decode("utf-8").replace("\r\n", "\n")
    except FileNotFoundError:
        return ""


@contextmanager
def _store_lock(root: Path, *, read_only: bool = False) -> Iterator[bool]:
    """Yield whether a lock was acquired. Readers never create the lock file."""
    if not read_only:
        # Validate the actual directory after mkdir, even if another writer
        # created it first. The lock file itself may be busy on Windows.
        _safe_control_path(root, directory=True).mkdir(parents=True, exist_ok=True)
    path = _safe_control_path(root, LOCK_FILENAME)
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if read_only:
        try:
            fd = os.open(path, os.O_RDONLY | flags)
        except FileNotFoundError:
            yield False
            return
    else:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LivingKnowledgeError(f"Expected a regular file at {path}")
        if os.name == "nt":
            _win_lock_file(fd, exclusive=not read_only, non_blocking=False)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        try:
            yield True
        finally:
            try:
                _release_lease_lock(fd)
            except OSError as exc:  # os.close below releases the lock regardless.
                logger.warning("Failed to release living-knowledge lock explicitly: %s", exc)
    finally:
        os.close(fd)


_T = TypeVar("_T")


_mutation_cancelled: ContextVar[Event | None] = ContextVar("mutation_cancelled", default=None)


@contextmanager
def cancellable_mutation(cancelled: Event) -> Iterator[None]:
    """Share a cancellation signal with this request's worker thread."""
    token = _mutation_cancelled.set(cancelled)
    try:
        yield
    finally:
        _mutation_cancelled.reset(token)


def _check_cancellation(*, committing: bool = False) -> None:
    cancelled = _mutation_cancelled.get()
    if cancelled is None:
        return
    if cancelled.is_set():
        raise LivingKnowledgeError("Request cancelled before the store update.")
    if committing:
        # This is the commit boundary. Finish all related writes, including
        # mirrors and later stores in a multi-store rebaseline, as one unit.
        _mutation_cancelled.set(None)


def _read_snapshot(root: Path, read: Callable[[], _T]) -> _T:
    """Retry a lockless checkout snapshot if its first writer started during the read."""
    with _store_lock(root, read_only=True) as locked:
        result = read()
        if locked or not _safe_control_path(root, LOCK_FILENAME).exists():
            return result
    with _store_lock(root, read_only=True) as locked:
        if not locked:
            raise LivingKnowledgeError("Living knowledge lock disappeared during snapshot.")
        return read()


def _record_operation(root: Path, dry_run: bool, operation: Callable[[], _T]) -> _T:
    if dry_run:
        return _read_snapshot(root, operation)
    with _store_lock(root):
        _check_cancellation()
        return operation()


def _workspace_root(workspace: Path | str) -> Path:
    return Path(workspace).expanduser().resolve()


def _resolve_inside(root: Path, raw: object, *, what: str) -> tuple[Path, str]:
    """Resolve ``raw`` below ``root`` and return ``(absolute, relative_posix)``."""
    text = str(raw if raw is not None else "")
    if not text.strip():
        raise ValueError(f"{what} path must not be empty.")
    if "\x00" in text:
        raise ValueError(f"{what} path contains a NUL byte: {text!r}")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not is_safe_path(root, resolved):
        raise ValueError(f"{what} path escapes the workspace: {text!r}")
    relative = resolved.relative_to(root).as_posix()
    if relative in {"", "."}:
        raise ValueError(f"{what} path must name a file inside the workspace, not its root.")
    return resolved, relative


def _checked_content(content: str, name: str) -> str:
    try:
        size = len(content.encode("utf-8"))
    except UnicodeEncodeError:
        raise LivingKnowledgeError(f"{name}: invalid Unicode surrogate.") from None
    if size > MAX_STORE_BYTES:
        raise LivingKnowledgeError(f"{name} exceeds MAX_STORE_BYTES={MAX_STORE_BYTES}")
    if "\x00" in content:
        raise LivingKnowledgeError(f"{name} contains a NUL byte")
    return content
