"""Manage host instructions without requiring the engine for rb init."""
from __future__ import annotations

import os
import secrets
import stat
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
    if not path.resolve().is_relative_to(root):
        raise ValueError(f"Path escapes the target directory: {path}")


def _read_template(root: Path, path: Path) -> bytes:
    _validate_path(root, path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Expected a regular file at {path}")
        data = stream.read(MAX_TEMPLATE_BYTES + 1)
    if len(data) > MAX_TEMPLATE_BYTES:
        raise ValueError(f"{path} exceeds {MAX_TEMPLATE_BYTES} bytes")
    return data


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
    root: Path | None = None

    def apply(self) -> None:
        if self.action == "unchanged":
            return
        # Preserve arbitrary bytes outside the managed block, even with mixed newlines.
        if self.root is not None:
            _validate_path(self.root, self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f".rb-init-{secrets.token_hex(16)}")
        # Let the OS apply the process umask without changing it globally.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(temp, flags, 0o644 if self.action == "created" else 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(self.content)
                stream.flush()
                if self.action == "updated":
                    os.chmod(temp, stat.S_IMODE(self.path.stat().st_mode))
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)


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
        try:
            original = _read_template(target, path)
        except FileNotFoundError:
            original = None
        managed = _block(template, relative) if relative.as_posix() in HOSTS else None
        content = template
        if original is not None:
            if managed:
                content = _update_instructions(original, path, managed)
            elif not force or relative.parts[0] == "artifacts":
                content = original
        action = "created" if original is None else "unchanged" if content == original else "updated"
        if len(content) > MAX_TEMPLATE_BYTES:
            raise ValueError(f"{path} would exceed {MAX_TEMPLATE_BYTES} bytes")
        changes.append(TemplateChange(path, action, content, target))
    return changes
