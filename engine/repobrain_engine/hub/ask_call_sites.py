"""Collect exact Python and shell call sites while keeping display lines aligned."""
from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

from repobrain_engine.hub._utils import (
    linked_directory,
    read_source_bytes,
    should_skip_dir,
)

_MAX_SHELL_FILE_BYTES = 2 * 1024 * 1024
_SHELL_SHEBANG = re.compile(
    rb"^#![ \t]*/(?:[^\s/]+/)*(?:env[ \t]+(?:-S[ \t]+)?)?(?:sh|bash|dash|ksh|zsh)(?=[ \t]|\r?$)"
)


def _walk_workspace(workspace: Path) -> Iterator[Path]:
    """Walk regular workspace directories once with safe symlink/skip pruning."""
    for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
        directory = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in {"data", "logs"} and not d.startswith(".")
            and not should_skip_dir(d) and not linked_directory(directory / d)
        )
        for fname in sorted(filenames):
            yield directory / fname


def _read_shell_source(workspace: Path, path: Path) -> bytes | None:
    """Read a bounded regular shell script, screening extensionless files by shebang."""
    if path.name in {"Dockerfile", "Makefile"}:
        return None
    try:
        return read_source_bytes(
            workspace,
            path,
            _MAX_SHELL_FILE_BYTES,
            first_line_pattern=None if path.name.endswith(".sh") else _SHELL_SHEBANG,
        )
    except (OSError, RuntimeError):
        return None


def _sort_python_files(workspace: Path, files: list[Path]) -> None:
    """Use the same cross-directory order before either query caps its hits."""
    files.sort(key=lambda p: p.relative_to(workspace).as_posix())


def _iter_python_files(workspace: Path) -> list[Path]:
    """Collect python files under workspace with lightweight skip rules."""
    files = [p for p in _walk_workspace(workspace) if p.name.endswith(".py")]
    _sort_python_files(workspace, files)
    return files


def _iter_shell_sources(workspace: Path) -> Iterator[tuple[Path, bytes]]:
    """Discover and read each script through the same bounded, regular-file handle."""
    for path in _walk_workspace(workspace):
        data = _read_shell_source(workspace, path)
        if data is not None:
            yield path, data


_SHELL_FUNCTION_DEF = re.compile(
    r"^\s*(?:function\s+([A-Za-z_]\w*)(?:\s*\(\s*\))?|([A-Za-z_]\w*)\s*\(\s*\))\s*(\{(?=\s|$)|$)",
    re.ASCII,
)
_SHELL_CALL_PREFIX = (
    r"(?:^|[;&|(])\s*(?:(?:if|then|elif|else|while|until|do|time|!|\{)\s+)*"
    r"(?:[A-Za-z_]\w*=[^\s;&|()]*\s+)*"
)


_SHELL_TRIVIA = re.compile(
    r"""(?<![^\s;&|()<>])\#[^\n]*|\\.|'[^']*(?:'|\Z)"""
    r'''|\$'(?:\\[\s\S]|[^'\\])*(?:'|\Z)|"(?:\\[\s\S]|[^"\\])*(?:"|\Z)'''
    r"|`(?:\\[\s\S]|[^`\\])*(?:`|\Z)"
    r"""|(?<!<)<<(?P<tabs>-?)[ \t]*(?P<label>'[^'\n]+'|"[^"\n]+"|[a-zA-Z_][\w-]*)"""
    r"(?=[ \t]*(?:[|;&#][^\n]*)?\n)"
)


def _mask_shell(source: str) -> str:
    """Hide quoted text, comments and heredoc bodies while preserving line and column offsets."""
    pieces = []
    pos = 0
    while match := _SHELL_TRIVIA.search(source, pos):
        pieces.append(source[pos:match.start()])
        pos = match.end()
        if match["label"]:
            label = match["label"].strip("'\"")
            indent = r"\t*" if match["tabs"] else ""
            body = source.index("\n", pos)
            end = re.compile(rf"^{indent}{re.escape(label)}$", re.MULTILINE).search(source, body)
            # Commands on a pipe after the delimiter are still code.
            pieces.append(" " * len(match[0]))
            pieces.append(_mask_shell(source[pos:body]))
            pos = end.end() if end else len(source)
            pieces.append(re.sub(r"[^\n]", " ", source[body:pos]))
        else:
            pieces.append(re.sub(r"[^\n]", " ", match[0]))
    pieces.append(source[pos:])
    return "".join(pieces)


def _shell_lines(data: bytes) -> tuple[list[str], list[str]]:
    """Keep display text aligned with shell code, including for extensionless scripts."""
    source = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    masked = _mask_shell(source)
    return source.removesuffix("\n").split("\n"), masked.removesuffix("\n").split("\n")


def _match_shell_function_def(lines: list[str], index: int) -> tuple[str, int, int] | None:
    """Return the name, opening-brace line and first body column in masked source."""
    header = _SHELL_FUNCTION_DEF.match(lines[index])
    if not header:
        return None
    name = header[1] or header[2]
    if header[3]:
        return name, index, header.end()
    for body in range(index + 1, len(lines)):
        if not lines[body].strip():
            continue  # Blank line or masked comment.
        brace = re.match(r"\s*\{(?=\s|$)", lines[body])
        if brace:
            return name, body, brace.end()
        break
    return None


class _CallSites:
    """Collect bounded evidence per exact spelling, even before definitions are known."""

    def __init__(self, names: list[str], limit: int, *, shell: bool = False, exact: bool = False):
        choices = "|".join(map(re.escape, names))
        flags = (0 if exact else re.IGNORECASE) | (re.ASCII if shell else 0)
        if shell:
            # Match a command word, allowing control keywords and environment assignments
            # before it. A name used as an argument or assignment value is not a call.
            self.pattern = re.compile(
                rf"{_SHELL_CALL_PREFIX}({choices})(?=$|[\s;&|)<>])",
                flags,
            )
        else:
            # Query identifiers match definitions without regard to case. Evidence
            # is later looked up using the exact name found in the declaration.
            self.pattern = re.compile(rf"\b({choices})\s*\(", flags)
        self.shell = shell
        self.exact = exact
        self.exact_names = set(names)
        self.lower_names = {n.lower() for n in names}
        self.limit = max(1, limit)
        self.calls: dict[str, list[str]] = {}

    def collect_ast(self, rel: Path, lines: list[str], tree: object) -> None:
        import ast as _ast

        matched: dict[str, set[int]] = {}
        for node in _ast.walk(tree):  # type: ignore[arg-type]
            if not isinstance(node, _ast.Call):
                continue
            func = node.func
            if isinstance(func, _ast.Name):
                callee = func.id
                lineno = int(getattr(func, "lineno", node.lineno))
            elif isinstance(func, _ast.Attribute):
                callee = func.attr
                lineno = int(getattr(func, "end_lineno", None) or getattr(func, "lineno", node.lineno))
            else:
                continue
            if self.exact:
                if callee not in self.exact_names:
                    continue
            elif callee.lower() not in self.lower_names:
                continue
            if 1 <= lineno <= len(lines):
                matched.setdefault(callee, set()).add(lineno)
        for callee, linenos in matched.items():
            sites = self.calls.setdefault(callee, [])
            for lineno in sorted(linenos):
                if len(sites) >= self.limit:
                    break
                sites.append(f"{rel}:{lineno}: {lines[lineno - 1].strip()}")

    def collect(self, rel: Path, lines: list[str], masked: list[str] | None = None) -> None:
        if self.shell:
            scan = masked if masked is not None else lines
            i = 0
            while i < len(scan):
                start = 0
                definition = _match_shell_function_def(scan, i)
                if definition:
                    # Skip only the declaration. Its body can include a recursive call.
                    _, i, start = definition
                for name in {m[1] for m in self.pattern.finditer(scan[i][start:])}:
                    sites = self.calls.setdefault(name, [])
                    if len(sites) < self.limit:
                        sites.append(f"{rel}:{i + 1}: {lines[i].strip()}")
                i += 1
            return

        for i, line in enumerate(lines, 1):
            if "(" not in line or line.lstrip().startswith(("def ", "async def ")):
                continue
            # Each name contributes at most one call site per line.
            for name in {m[1] for m in self.pattern.finditer(line)}:
                sites = self.calls.setdefault(name, [])
                if len(sites) < self.limit:
                    sites.append(f"{rel}:{i}: {line.strip()}")
