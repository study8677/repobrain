"""Manage host instructions without requiring the engine for rb init."""
from __future__ import annotations

import hashlib
import os
import stat
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

MAX_TEMPLATE_BYTES = 10_000_000
HOSTS = (
    "AGENTS.md", "CLAUDE.md", ".cursorrules", ".windsurfrules", ".clinerules",
    ".github/copilot-instructions.md", ".trae/rules/project_rules.md",
)
COMMANDS = ("rb context", "rb ask", "rb pitfall add", "rb pitfall list", "rb pitfall extract")
START = b"<!-- repobrain:living-knowledge:start -->"
END = b"<!-- repobrain:living-knowledge:end -->"
OLD_START = b"<!-- repobrain:guardrails:start -->"
OLD_END = b"<!-- repobrain:guardrails:end -->"


def templates_dir() -> Path:
    """Locate bundled templates in either an editable installation or a wheel."""
    return Path(str(resources.files("rb_cli") / "templates"))


def _block(data: bytes, path: Path, start: bytes = START, end: bytes = END) -> bytes | None:
    if start not in data and end not in data:
        return None
    if data.count(start) != 1 or data.count(end) != 1 or data.index(start) > data.index(end):
        raise ValueError(f"{path} has ambiguous RepoBrain markers. Keep exactly one start/end pair.")
    return data[data.index(start):data.index(end) + len(end)]


def _update_instructions(original: bytes, path: Path, managed: bytes) -> bytes:
    """Replace only RepoBrain text, including the retired Codex instructions."""
    if path.name == "AGENTS.md":
        old = _block(original, path, OLD_START, OLD_END)
        if old:
            before, _, after = original.partition(old)
            if (before and not before.endswith(b"\n")) or (after and not after.startswith((b"\n", b"\r\n"))):
                raise ValueError(f"{path} has ambiguous RepoBrain markers. Put them on separate lines.")
            original = before + after.removeprefix(b"\r").removeprefix(b"\n")
    previous = _block(original, path)
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    managed = managed.replace(b"\r\n", b"\n").replace(b"\n", newline)
    if previous:
        return original.replace(previous, managed)
    separator = newline if original.endswith(b"\n") else newline * 2
    return original + (separator if original else b"") + managed + newline


def _validate_path(root: Path, path: Path) -> None:
    current = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        if stat.S_ISLNK(mode) or (hasattr(current, "is_junction") and current.is_junction()):
            raise ValueError(f"Refusing symlink at {current}")
        if current != path and not stat.S_ISDIR(mode):
            raise ValueError(f"Expected a directory at {current}")
        if current == path and not stat.S_ISREG(mode):
            raise ValueError(f"Expected a regular file at {path}")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Path escapes the target directory: {path}")


@dataclass(frozen=True)
class FileSnapshot:
    info: os.stat_result
    data: bytes

    def verify(self, root: Path, path: Path) -> None:
        current = _snapshot(root, path)
        if (current is None or not os.path.samestat(self.info, current.info)
                or self.info.st_mode != current.info.st_mode or self.data != current.data):
            raise ValueError(f"{path.name} changed during installation or removal. Retry the command.")


def _check_size(path: Path, content: bytes) -> None:
    if len(content) > MAX_TEMPLATE_BYTES:
        raise ValueError(f"{path} exceeds {MAX_TEMPLATE_BYTES} bytes")


def _snapshot(root: Path, path: Path) -> FileSnapshot | None:
    _validate_path(root, path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file at {path}")
        data = stream.read(MAX_TEMPLATE_BYTES + 1)
    _check_size(path, data)
    return FileSnapshot(info, data)


def _read_template(root: Path, path: Path) -> bytes:
    current = _snapshot(root, path)
    if current is None:
        raise FileNotFoundError(path)
    return current.data


_INSTALL_LOCKS_GUARD = threading.Lock()
_INSTALL_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock(key: str) -> threading.Lock:
    with _INSTALL_LOCKS_GUARD:
        lock = _INSTALL_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INSTALL_LOCKS[key] = lock
        return lock


@contextmanager
def install_lock(root: Path) -> Iterator[None]:
    """Serialize rb init planning and publication without requiring the engine."""
    root.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import msvcrt

        key = str(root.resolve()).casefold()
        lock_dir = Path(tempfile.gettempdir()) / "repobrain-install-locks"
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = lock_dir / f"{hashlib.sha256(key.encode('utf-8')).hexdigest()}.lock"
        with _thread_lock(key), lock.open("a+b") as stream:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


@contextmanager
def _publish(root: Path, path: Path, original: FileSnapshot | None, *, remove: bool = False) -> Iterator[Path]:
    """Stage on the same volume. Never overwrite an editor's concurrent save."""
    _validate_path(root, path)
    if original is not None:
        original.verify(root, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    prefix = ".rb-codex-" if path.name == "AGENTS.md" else ".rb-install-"
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=path.parent))
    saved = directory / path.name
    updated = directory / f"{path.name}.new"
    try:
        yield updated
        _validate_path(root, path)
        if original is not None:
            # Recheck the actual file removed from the live name. A check
            # before os.replace alone still races editors that ignore locks.
            try:
                os.replace(path, saved)
            except FileNotFoundError as exc:
                raise ValueError(f"{path} changed. Retry the command.") from exc
        try:
            if original is not None:
                original.verify(root, saved)
            if not remove:
                try:
                    os.link(updated, path)
                except FileExistsError as exc:
                    raise ValueError(f"{path} changed. Retry the command.") from exc
        except BaseException:
            if original is not None:
                try:
                    os.link(saved, path)
                except OSError as exc:
                    raise ValueError(
                        f"{path.name} changed or could not be restored. Original saved at {saved}."
                    ) from exc
                saved.unlink()
            raise
        if original is not None:
            saved.unlink()
    finally:
        updated.unlink(missing_ok=True)
        if not os.path.lexists(saved):
            directory.rmdir()


def check_host_adapters(directory: Path, *, canonical_dir: Path | None = None) -> dict[str, str]:
    """Return problems by filename, checking markers, commands and identical managed text."""
    directory = directory.resolve()
    problems = {}
    reference = None
    if canonical_dir:
        canonical_dir = canonical_dir.resolve()
        path = canonical_dir / HOSTS[0]
        try:
            reference = _block(_read_template(canonical_dir, path), path)
        except (OSError, ValueError) as exc:
            return {path.name: f"Invalid canonical adapter: {exc}"}
        if reference is None:
            return {path.name: "missing canonical managed block"}
    for name in HOSTS:
        path = directory / name
        try:
            data = _read_template(directory, path)
            if name == "AGENTS.md" and _block(data, path, OLD_START, OLD_END):
                problems[name] = "retired RepoBrain instructions"
                continue
            block = _block(data, path)
        except FileNotFoundError:
            problems[name] = "missing file"
            continue
        except (OSError, ValueError) as exc:
            problems[name] = str(exc)
            continue
        if block is None:
            problems[name] = "missing managed block"
        elif missing := [cmd for cmd in COMMANDS if f"`{cmd}`".encode() not in block]:
            problems[name] = "missing commands " + ", ".join(missing)
        elif reference is None:
            reference = block
        elif block.replace(b"\r\n", b"\n") != reference.replace(b"\r\n", b"\n"):
            problems[name] = "managed instructions differ"
    return problems


@dataclass(frozen=True)
class TemplateChange:
    path: Path
    action: str
    content: bytes
    root: Path
    original: FileSnapshot | None

    def apply(self) -> None:
        if self.action == "unchanged":
            return
        # Preserve arbitrary bytes outside the managed block, even with mixed newlines.
        with _publish(self.root, self.path, self.original) as temp:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            fd = os.open(temp, flags, 0o644 if self.original is None else 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(self.content)
                stream.flush()
                if self.original is not None:
                    os.chmod(temp, stat.S_IMODE(self.original.info.st_mode))
                os.fsync(stream.fileno())


def plan_init(templates: Path, target: Path, *, force: bool) -> list[TemplateChange]:
    """Build the complete plan before creating any directories or editing files."""
    if target.is_symlink():
        raise ValueError(f"Refusing symlink at {target}")
    target = target.resolve()
    templates = templates.resolve()
    for parent in (target, *target.parents):
        if parent.exists():
            if not parent.is_dir():
                raise ValueError(f"Expected a directory at {parent}")
            break
    sources = {
        p.relative_to(templates): _read_template(templates, p)
        for p in sorted(templates.rglob("*"))
        if (p.is_symlink() or not p.is_dir()) and "__pycache__" not in p.parts
    }
    sources[Path("artifacts/.gitkeep")] = b""
    sources[Path("artifacts/logs/.gitkeep")] = b""
    changes = []
    for relative, template in sources.items():
        path = target / relative
        snapshot = _snapshot(target, path)
        original = snapshot.data if snapshot is not None else None
        managed = _block(template, relative) if relative.as_posix() in HOSTS else None
        content = template
        if original is not None:
            if managed:
                content = _update_instructions(original, path, managed)
            elif not force or relative.parts[0] == "artifacts":
                content = original
        action = "created" if original is None else "unchanged" if content == original else "updated"
        _check_size(path, content)
        changes.append(TemplateChange(path, action, content, target, snapshot))
    return changes
