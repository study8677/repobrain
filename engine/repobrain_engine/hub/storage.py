"""Generation-based storage for RepoBrain knowledge artifacts.

The control directory remains ``<workspace>/.repobrain``.  Knowledge artifacts
live in immutable-ish generation directories below it and readers resolve the
last refreshed generation through ``current.json``. Ask pins the compatible
generation for its current commit. A refresh writes a complete
candidate generation first and promotes it with one atomic pointer replace.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeGuard

logger = logging.getLogger(__name__)


GENERATION_SCHEMA_VERSION = 1
CURRENT_FILENAME = "current.json"
GENERATIONS_DIRNAME = "generations"
RUNS_DIRNAME = "runs"
DEFAULT_KEEP_GENERATIONS = 10
_MAX_UNPUBLISHED_CANDIDATES = 2
_READ_LEASE_FILENAME = ".read.lock"
_PRUNING_PREFIX = ".pruning-"

_knowledge_root_override: ContextVar[Path | None] = ContextVar(
    "repobrain_knowledge_root_override",
    default=None,
)


def atomic_write_text(
    path: Path, content: str, *, newline: str | None = None, mode: int | None = None,
) -> None:
    """Persist an artifact completely before exposing its completion marker."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as handle:
            handle.write(content)
            handle.flush()
            if mode is not None:
                os.chmod(temporary, mode)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: object) -> None:
    """Atomically save a JSON checkpoint or artifact."""
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def control_root(workspace: Path) -> Path:
    """Return the project-local RepoBrain control directory."""
    return workspace.expanduser().resolve() / ".repobrain"


def _is_valid_storage_id(value: object) -> TypeGuard[str]:
    """Return True when *value* is a safe single-segment storage identifier."""
    if not isinstance(value, str) or value != value.strip():
        return False
    if not value or value in {".", ".."}:
        return False
    if "/" in value or "\\" in value:
        return False
    return Path(value).name == value


def read_current_pointer(workspace: Path) -> dict[str, object] | None:
    """Read and validate the active generation pointer."""
    path = control_root(workspace) / CURRENT_FILENAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != GENERATION_SCHEMA_VERSION:
        return None
    generation = payload.get("generation")
    if not _is_valid_storage_id(generation):
        return None
    generation_root = control_root(workspace) / GENERATIONS_DIRNAME / generation
    try:
        return payload if generation_root.is_dir() else None
    except OSError:
        return None


def active_generation_root(workspace: Path) -> Path | None:
    """Return the active generation directory, if a valid pointer exists."""
    pointer = read_current_pointer(workspace)
    if pointer is None:
        return None
    return control_root(workspace) / GENERATIONS_DIRNAME / str(pointer["generation"])


def knowledge_root(workspace: Path) -> Path:
    """Resolve the knowledge directory used by the current operation.

    During refresh this returns the staging generation selected by
    :func:`use_knowledge_root`.  Normal readers use the active generation and
    fall back to the legacy root layout when no generation has been promoted.
    """
    override = _knowledge_root_override.get()
    if override is not None:
        return override
    active = active_generation_root(workspace)
    return active if active is not None else control_root(workspace)


def _win_lock_file(fd: int, *, exclusive: bool, non_blocking: bool) -> None:
    """Acquire a Win32 shared or exclusive byte-range lock via ``LockFileEx``."""
    import ctypes
    import msvcrt

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    lock_ex = kernel32.LockFileEx
    lock_ex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_OVERLAPPED),
    ]
    lock_ex.restype = ctypes.c_int

    flags = 0
    if exclusive:
        flags |= 0x00000002  # LOCKFILE_EXCLUSIVE_LOCK
    if non_blocking:
        flags |= 0x00000001  # LOCKFILE_FAIL_IMMEDIATELY

    handle = msvcrt.get_osfhandle(fd)
    overlapped = _OVERLAPPED()
    if not lock_ex(handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
        raise ctypes.WinError(ctypes.get_last_error())


def _win_unlock_file(fd: int) -> None:
    """Release a Win32 byte-range lock acquired via ``LockFileEx``."""
    import ctypes
    import msvcrt

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", ctypes.c_uint32),
            ("OffsetHigh", ctypes.c_uint32),
            ("hEvent", ctypes.c_void_p),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    unlock_ex = kernel32.UnlockFileEx
    unlock_ex.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(_OVERLAPPED),
    ]
    unlock_ex.restype = ctypes.c_int

    handle = msvcrt.get_osfhandle(fd)
    overlapped = _OVERLAPPED()
    if not unlock_ex(handle, 0, 1, 0, ctypes.byref(overlapped)):
        raise ctypes.WinError(ctypes.get_last_error())


def _generation_lease_path(generation_dir: Path) -> Path:
    """Return the read-lease lock file path for *generation_dir*.

    On Windows the lease lives next to the generation directory so the pruner
    can ``rmtree(generation_dir)`` while still holding the exclusive lock.
    On POSIX it lives inside the generation directory so atomic rename + delete
    under the exclusive lock leaves zero stray lock files behind.
    """
    if os.name == "nt":
        return generation_dir.parent / f".{generation_dir.name}{_READ_LEASE_FILENAME}"
    return generation_dir / _READ_LEASE_FILENAME


def _acquire_shared_lock(fd: int) -> None:
    """Acquire a blocking shared OS file lock (allows concurrent readers)."""
    if os.name == "nt":
        _win_lock_file(fd, exclusive=False, non_blocking=False)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_SH)


def _acquire_exclusive_nonblocking_lock(fd: int) -> None:
    """Acquire a non-blocking exclusive OS file lock."""
    if os.name == "nt":
        _win_lock_file(fd, exclusive=True, non_blocking=True)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_lease_lock(fd: int) -> None:
    """Release a shared or exclusive lease lock on *fd*."""
    if os.name == "nt":
        _win_unlock_file(fd)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _try_prune_generation(entry: Path) -> bool:
    """Atomically claim and remove *entry* while holding an exclusive lease lock.

    Returns True if the generation was removed, False if it is currently in use
    by a concurrent reader or could not be removed.
    """
    lease_path = _generation_lease_path(entry)
    try:
        fd = os.open(lease_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        logger.warning("Failed to open read-lease lock for %s: %s", entry.name, exc)
        return False

    locked = False
    try:
        try:
            _acquire_exclusive_nonblocking_lock(fd)
            locked = True
        except OSError:
            logger.debug("Deferring pruning of in-use generation %s", entry.name)
            return False

        if os.name != "nt":
            # Guard against a concurrent pruner having already detached entry.
            if not lease_path.exists() or not os.path.samefile(fd, lease_path):
                return False
            trash_dir = entry.parent / f"{_PRUNING_PREFIX}{entry.name}-{uuid.uuid4().hex[:8]}"
            try:
                entry.rename(trash_dir)
            except OSError as exc:
                logger.warning("Failed to detach generation %s for pruning: %s", entry.name, exc)
                return False
            try:
                shutil.rmtree(trash_dir)
            except OSError as exc:
                logger.warning("Failed to remove detached generation %s: %s", entry.name, exc)
                return False
            return True

        # Windows: lock file is external to entry, so rmtree succeeds under lock.
        if not entry.is_dir():
            return False
        try:
            shutil.rmtree(entry)
        except OSError as exc:
            logger.warning("Failed to prune generation %s: %s", entry.name, exc)
            return False
        return True
    finally:
        if locked:
            try:
                _release_lease_lock(fd)
            except OSError:
                pass
        os.close(fd)
        if os.name == "nt" and not entry.exists():
            try:
                lease_path.unlink(missing_ok=True)
            except OSError:
                pass


@contextmanager
def use_knowledge_root(path: Path) -> Iterator[Path]:
    """Temporarily route all storage-aware readers/writers to ``path``.

    When ``path`` is a generation directory under ``generations/``,
    holds a blocking shared read lease so concurrent GC defers pruning it until
    every reader finishes.
    """
    resolved = path.expanduser().resolve()
    lease_fd: int | None = None
    if resolved.parent.name == GENERATIONS_DIRNAME:
        if not resolved.is_dir():
            raise FileNotFoundError(f"Missing knowledge generation: {resolved.name}")
        lease_path = _generation_lease_path(resolved)
        lease_fd = os.open(lease_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _acquire_shared_lock(lease_fd)
            still_valid = (
                resolved.is_dir()
                if os.name == "nt"
                else (lease_path.exists() and os.path.samefile(lease_fd, lease_path))
            )
            if not still_valid:
                raise FileNotFoundError(
                    f"Generation {resolved.name} was pruned before read lease was established."
                )
        except BaseException:
            try:
                _release_lease_lock(lease_fd)
            except OSError:
                pass
            os.close(lease_fd)
            raise
    token = _knowledge_root_override.set(resolved)
    try:
        yield resolved
    finally:
        _knowledge_root_override.reset(token)
        if lease_fd is not None:
            try:
                _release_lease_lock(lease_fd)
            except OSError:
                pass
            os.close(lease_fd)


def _copy_generation_file(src: str, dst: str) -> str:
    """Hardlink immutable agent Markdown docs when possible; copy mutable metadata."""
    src_path = Path(src)
    if src_path.suffix == ".md" and "agents" in src_path.parts:
        try:
            os.link(src, dst)
            return dst
        except OSError:
            pass
    return shutil.copy2(src, dst)


def create_generation(
    workspace: Path,
    generation: str,
    *,
    clone_active: bool,
    source_generation: str | None = None,
) -> Path:
    """Create a candidate generation, optionally cloning an existing one."""
    if not _is_valid_storage_id(generation):
        raise ValueError(f"Invalid generation id: {generation!r}")
    root = control_root(workspace)
    target = root / GENERATIONS_DIRNAME / generation
    if target.exists():
        raise FileExistsError(f"Generation already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if source_generation is not None:
        if not _is_valid_storage_id(source_generation):
            raise ValueError(f"Invalid source generation id: {source_generation!r}")
        active = root / GENERATIONS_DIRNAME / source_generation
        if not active.is_dir():
            raise FileNotFoundError(f"Missing source generation: {active}")
    else:
        active = active_generation_root(workspace) if clone_active else None
    target.mkdir()
    # Hide even a partially copied snapshot from legacy version discovery.
    # save_recovery replaces this marker once the task inputs are durable.
    atomic_write_json(target / "resume.json", {"invalidated": True})
    if active is not None:
        # The retrieval store can still be changing in a published generation.
        with graph_store_lock(active):
            shutil.copytree(
                active,
                target,
                dirs_exist_ok=True,
                copy_function=_copy_generation_file,
                ignore=shutil.ignore_patterns(_READ_LEASE_FILENAME, "published.json", "resume.json"),
            )
    return target


def new_generation_id(head_sha: str | None) -> str:
    """Build a filesystem-safe generation id."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    suffix = (head_sha or "no-head")[:12]
    return f"{stamp}-{suffix}"


def _finish_publication(directory: Path, pointer: dict[str, object]) -> None:
    """A receipt is evidence of a committed pointer, never an intent to commit."""
    atomic_write_json(directory / "published.json", pointer)
    (directory / "resume.json").unlink(missing_ok=True)


def promote_generation(
    workspace: Path,
    *,
    generation: str,
    head_sha: str,
    merkle_root: str,
    snapshot_path: str = "snapshot.json",
) -> dict[str, object]:
    """Atomically make a completed generation visible to readers."""
    if not _is_valid_storage_id(generation):
        raise ValueError(f"Invalid generation id: {generation!r}")
    root = control_root(workspace)
    generation_root = root / GENERATIONS_DIRNAME / generation
    if not generation_root.is_dir():
        raise FileNotFoundError(f"Cannot promote missing generation: {generation_root}")
    payload: dict[str, object] = {
        "schema_version": GENERATION_SCHEMA_VERSION,
        "generation": generation,
        "head_sha": head_sha,
        "merkle_root": merkle_root,
        "snapshot_path": snapshot_path,
        "promoted_at": datetime.now(timezone.utc).isoformat(),
    }
    root.mkdir(parents=True, exist_ok=True)
    pointer = root / CURRENT_FILENAME
    # Repair a crash after a previous pointer switch before retiring that
    # pointer. While it is current the generation is already authoritative.
    prior = read_current_pointer(workspace)
    if prior and prior["generation"] != generation:
        previous = root / GENERATIONS_DIRNAME / str(prior["generation"])
        if (previous / "resume.json").exists():
            _finish_publication(previous, prior)
    atomic_write_json(pointer, payload)
    _finish_publication(generation_root, payload)
    # Compatibility/diagnostic marker only.  Incremental truth comes from the
    # active generation pointer and its snapshot.
    atomic_write_text(root / ".last_refresh_sha", head_sha)
    prune_generations(workspace)
    return payload


def write_run_record(workspace: Path, run_id: str, payload: dict[str, object]) -> Path:
    """Persist an auditable incremental-run document."""
    if not _is_valid_storage_id(run_id):
        raise ValueError(f"Invalid run id: {run_id!r}")
    runs_dir = control_root(workspace) / RUNS_DIRNAME
    path = runs_dir / f"{run_id}.json"
    atomic_write_json(path, payload)
    return path


def _acquire_os_lock(fd: int) -> None:
    """Acquire a non-blocking exclusive OS file lock on *fd*."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _release_os_lock(fd: int) -> None:
    """Release an OS file lock on *fd*."""
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def graph_store_lock(directory: Path) -> Iterator[None]:
    """Serialize graph writers on a stable file outside replaceable generations."""
    control = directory
    if directory.parent.name == GENERATIONS_DIRNAME and directory.parent.parent.name == ".repobrain":
        control = directory.parent.parent
    control.mkdir(parents=True, exist_ok=True)
    with (control / "graph.lock").open("a+b") as lock:
        if os.name == "nt":
            _win_lock_file(lock.fileno(), exclusive=True, non_blocking=False)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            _release_lease_lock(lock.fileno())


@contextmanager
def refresh_lock(workspace: Path) -> Iterator[Path]:
    """Serialize refresh processes for one workspace via an OS file lock.

    Using ``flock`` (POSIX) / ``msvcrt.locking`` (Windows) avoids the
    create-then-write PID race and automatically releases the lock if a
    process crashes or is killed.
    """
    root = control_root(workspace)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "refresh.lock"

    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            _acquire_os_lock(fd)
            locked = True
        except OSError:
            try:
                holder = path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                holder = ""
            detail = f" (pid {holder})" if holder else ""
            raise RuntimeError(
                f"Another RepoBrain refresh is active for this workspace{detail}."
            ) from None

        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, str(os.getpid()).encode("utf-8"))
        os.fsync(fd)
        yield path
    finally:
        if locked:
            try:
                _release_os_lock(fd)
            except OSError:
                pass
        os.close(fd)


def remove_generation(path: Path) -> None:
    """Remove an unpromoted candidate generation."""
    if path.is_dir():
        shutil.rmtree(path)


def _keep_generations_limit(override: int | None = None) -> int:
    if override is not None:
        return override
    raw = os.environ.get("RB_KEEP_GENERATIONS")
    if raw is None or not raw.strip():
        return DEFAULT_KEEP_GENERATIONS
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_KEEP_GENERATIONS


def historical_generation(directory: Path) -> bool:
    """Exclude unfinished tasks, including receipts left by older writers."""
    if directory.name.startswith(_PRUNING_PREFIX) or (directory / "resume.json").exists():
        return False
    status = directory / "status.json"
    if status.exists():
        try:
            data = json.loads(status.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(data, dict) or data.get("overall_status") != "success":
            return False
    return (directory / "published.json").is_file() or (directory / "snapshot.json").is_file()


def prune_generations(workspace: Path, *, keep_published: int | None = None) -> list[str]:
    """Prune old generations beyond the retention limit to bound disk usage.

    Always preserves:
    - the active generation referenced by ``current.json``
    - the newest ``keep_published`` published generations (default 10; <=0 disables GC)
    - up to ``_MAX_UNPUBLISHED_CANDIDATES`` non-invalidated resumable candidates

    Returns:
        List of removed generation directory names.
    """
    limit = _keep_generations_limit(keep_published)
    if limit <= 0:
        return []
    generations_dir = control_root(workspace) / GENERATIONS_DIRNAME
    if not generations_dir.is_dir():
        return []

    active = read_current_pointer(workspace)
    if active is None:
        logger.warning(
            "Deferring generation pruning because current.json does not identify a valid active generation."
        )
        return []
    active_name = str(active["generation"])

    published: list[Path] = []
    resumable: list[Path] = []
    invalid_or_stale: list[Path] = []

    for entry in sorted(generations_dir.iterdir(), key=lambda p: p.name, reverse=True):
        if not entry.is_dir():
            continue
        if entry.name == active_name:
            continue
        if entry.name.startswith(_PRUNING_PREFIX):
            # Best-effort cleanup of detached tombstones left by a crashed pruner.
            try:
                shutil.rmtree(entry)
            except OSError:
                pass
            continue
        resume_path = entry / "resume.json"
        if resume_path.exists():
            try:
                record = json.loads(resume_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                invalid_or_stale.append(entry)
                continue
            if isinstance(record, dict) and not record.get("invalidated"):
                resumable.append(entry)
            else:
                invalid_or_stale.append(entry)
            continue
        if historical_generation(entry):
            published.append(entry)
        else:
            invalid_or_stale.append(entry)

    keep_names = {active_name}
    for entry in published:
        if len(keep_names) >= limit:
            break
        keep_names.add(entry.name)
    for entry in resumable[:_MAX_UNPUBLISHED_CANDIDATES]:
        keep_names.add(entry.name)

    removed: list[str] = []
    for entry in (*published, *resumable, *invalid_or_stale):
        if entry.name in keep_names:
            continue
        if _try_prune_generation(entry):
            removed.append(entry.name)
    return removed
