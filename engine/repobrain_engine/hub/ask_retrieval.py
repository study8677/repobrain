"""Find source definitions, call sites and registrations for local Ask evidence."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path

from repobrain_engine.hub._constants import SKIP_DIRS
from repobrain_engine.hub._utils import (
    linked_directory,
    read_source_bytes,
    should_skip_dir,
)
from repobrain_engine.hub.storage import knowledge_root
from repobrain_engine.hub.working_context import current_working_context

_MAX_SHELL_FILE_BYTES = 2 * 1024 * 1024
_SHELL_SHEBANG = re.compile(
    rb"^#![ \t]*/(?:[^\s/]+/)*(?:env[ \t]+(?:-S[ \t]+)?)?(?:sh|bash|dash|ksh|zsh)(?=[ \t]|\r?$)"
)
_SHELL_FUNCTION_DEF = re.compile(
    r"^\s*(?:function\s+([A-Za-z_]\w*)(?:\s*\(\s*\))?|([A-Za-z_]\w*)\s*\(\s*\))\s*(\{(?=\s|$)|$)",
    re.ASCII,
)


def _iter_python_files(workspace: Path) -> list[Path]:
    """Collect python files under workspace with lightweight skip rules."""
    skip_dirs = SKIP_DIRS | {"data", "logs"}
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = sorted(
            d for d in dirnames if d not in skip_dirs and not d.startswith(".")
        )
        for fname in sorted(filenames):
            if fname.endswith(".py"):
                files.append(Path(dirpath) / fname)
    files.sort(key=lambda p: p.relative_to(workspace).as_posix())
    return files


def _iter_shell_sources(workspace: Path) -> Iterator[tuple[Path, bytes]]:
    """Discover and read each script through the same bounded, regular-file handle."""
    for dirpath, dirnames, filenames in os.walk(workspace, followlinks=False):
        directory = Path(dirpath)
        dirnames[:] = [
            d for d in dirnames
            if d not in {"data", "logs"} and not d.startswith(".")
            and not should_skip_dir(d) and not linked_directory(directory / d)
        ]
        for fname in filenames:
            if fname in {"Dockerfile", "Makefile"}:
                continue
            path = directory / fname
            try:
                data = read_source_bytes(
                    workspace, path, _MAX_SHELL_FILE_BYTES,
                    first_line_pattern=None if fname.endswith(".sh") else _SHELL_SHEBANG,
                )
            except (OSError, RuntimeError):
                continue
            if data is not None:
                yield path, data


def _iter_shell_files(workspace: Path) -> list[Path]:
    """Collect shell script paths for callers of the pipeline helpers."""
    return [path for path, _ in _iter_shell_sources(workspace)]


def _extract_identifiers(question: str) -> list[str]:
    """Extract candidate symbol identifiers from user question."""
    # Unicode word boundaries would merge the identifier with adjacent CJK text.
    ids = re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b", question, re.ASCII)
    seen: set[str] = set()
    out: list[str] = []
    for item in ids:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _find_function_defs(workspace: Path, identifiers: list[str]) -> list[dict[str, object]]:
    """Find function definitions matching identifiers.

    Results are prioritized: matches in files whose stem contains an
    identifier are ranked first (the actual module, not a wrapper).

    .. deprecated::
        Legacy function using AST parsing. The new ask pipeline uses
        LLM-based analysis via ``agents/*.md`` instead.
    """
    import ast as _ast  # lazy import for legacy path

    if not identifiers:
        return []
    targets = {x.lower() for x in identifiers}
    matches: list[dict[str, object]] = []
    for fpath in _iter_python_files(workspace):
        try:
            source = fpath.read_text(encoding="utf-8", errors="replace")
            tree = _ast.parse(source)
            lines = source.splitlines()
        except (OSError, SyntaxError, ValueError):
            continue

        rel = str(fpath.relative_to(workspace))
        stem = fpath.stem.lower()
        # Boost: file stem contains one of the target identifiers
        file_match = any(t in stem for t in targets)

        for node in _ast.walk(tree):
            if isinstance(node, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                name = node.name
                if name.lower() not in targets:
                    continue
                start = int(getattr(node, "lineno", 1))
                end = int(getattr(node, "end_lineno", start))
                snippet = "\n".join(lines[start - 1 : min(end, start + 20)])
                matches.append(
                    {
                        "name": name,
                        "file": rel,
                        "start": start,
                        "end": end,
                        "snippet": snippet,
                        "_file_match": file_match,
                    }
                )

    # Sort: file-name matches first, then by path length (shorter = less nested)
    matches.sort(key=lambda m: (not m.get("_file_match", False), len(str(m.get("file", "")))))
    # Clean internal key before returning
    for m in matches:
        m.pop("_file_match", None)
    return matches[:6]


def _find_call_sites(workspace: Path, func_name: str, limit: int = 12) -> list[str]:
    """Find call sites for a function name."""
    import ast as _ast

    if not func_name or limit <= 0:
        return []
    calls: list[str] = []
    for fpath in _iter_python_files(workspace):
        try:
            rel = fpath.relative_to(workspace)
            source = fpath.read_text(encoding="utf-8", errors="replace")
            tree = _ast.parse(source)
        except (OSError, SyntaxError, ValueError):
            continue
        lines = source.splitlines()
        matched_lines: set[int] = set()
        for node in _ast.walk(tree):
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
            if callee == func_name and 1 <= lineno <= len(lines):
                matched_lines.add(lineno)
        for lineno in sorted(matched_lines):
            calls.append(f"{rel}:{lineno}: {lines[lineno - 1].strip()}")
            if len(calls) >= limit:
                return calls
    return calls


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


def _find_shell_function_defs(workspace: Path, identifiers: list[str]) -> list[dict[str, object]]:
    """Find shell function definitions matching identifiers."""
    if not identifiers:
        return []
    targets = {x.lower() for x in identifiers}
    matches: list[dict[str, object]] = []

    for fpath, data in _iter_shell_sources(workspace):
        lines, masked = _shell_lines(data)
        i = 0
        while i < len(lines):
            definition = _match_shell_function_def(masked, i)
            if not definition or definition[0].lower() not in targets:
                i += 1
                continue

            name, body, _ = definition
            start = i + 1
            brace_balance = masked[body].count("{") - masked[body].count("}")
            end = body + 1
            while end < len(masked) and brace_balance > 0:
                brace_balance += masked[end].count("{") - masked[end].count("}")
                end += 1
            snippet = "\n".join(lines[start - 1 : min(end, start + 25)])
            matches.append(
                {
                    "name": name,
                    "file": str(fpath.relative_to(workspace)),
                    "start": start,
                    "end": end,
                    "snippet": snippet,
                }
            )
            i = end
            if len(matches) >= 6:
                return matches
    return matches


def _find_shell_call_sites(workspace: Path, func_name: str, limit: int = 12) -> list[str]:
    """Find shell call sites for a function name."""
    # Match a command word, allowing control keywords and environment assignments
    # before it. A name used as an argument or assignment value is not a call.
    call_pattern = re.compile(
        r"(?:^|[;&|(])\s*(?:(?:if|then|elif|else|while|until|do|time|!|\{)\s+)*"
        r"(?:[A-Za-z_]\w*=[^\s;&|()]*\s+)*"
        rf"{re.escape(func_name)}(?=$|[\s;&|)<>])",
        re.ASCII,
    )
    calls: list[str] = []
    for fpath, data in _iter_shell_sources(workspace):
        lines, masked = _shell_lines(data)
        rel = fpath.relative_to(workspace)
        i = 0
        while i < len(masked):
            start = 0
            definition = _match_shell_function_def(masked, i)
            if definition:
                # Skip only the declaration. Its body can include a recursive call.
                _, i, start = definition
            if call_pattern.search(masked[i][start:]):
                calls.append(f"{rel}:{i + 1}: {lines[i].strip()}")
                if len(calls) >= limit:
                    return calls
            i += 1
    return calls


def _extract_blueprints_from_app(workspace: Path) -> list[str]:
    """Extract blueprint modules from backend app factory registration."""
    app_path = workspace / "backend" / "app.py"
    if not app_path.is_file():
        return []
    try:
        text = app_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return re.findall(r'"backend\.blueprints\.([a-zA-Z0-9_]+)"', text)


def _build_retrieval_semantic_answer(workspace: Path, question: str) -> str | None:
    """Build a semantic answer from retrieval artifacts and code evidence."""
    if current_working_context().prompt:
        return None  # Never return cached retrieval as current facts after edits.
    q = question.strip()
    if not q:
        return None

    lines: list[str] = []
    scan_report = knowledge_root(workspace) / "scan_report.json"
    if scan_report.is_file():
        try:
            payload = json.loads(scan_report.read_text(encoding="utf-8"))
            lines.append(
                "[retrieval] "
                f"files={payload.get('file_count', 0)}, "
                f"elapsed={payload.get('scan_elapsed_seconds', 0.0)}s"
            )
        except (OSError, ValueError, TypeError):
            pass

    if ("blueprint" in q.lower()) or ("模块" in q and "注册" in q):
        bps = _extract_blueprints_from_app(workspace)
        if bps:
            lines.append("后端注册的 blueprint 模块:")
            lines.extend([f"- {m}" for m in bps])
            lines.append("证据: backend/app.py")
            return "\n".join(lines)

    identifiers = _extract_identifiers(q)
    if not identifiers:
        return None

    py_defs = _find_function_defs(workspace, identifiers)
    sh_defs = _find_shell_function_defs(workspace, identifiers)
    if not py_defs and not sh_defs:
        return None

    # A capped list of same-named definitions cannot identify the implementation.
    names = [str(item["name"]) for item in (*py_defs, *sh_defs)]
    if len(set(names)) != len(names) or len(py_defs) > 3 or len(sh_defs) > 3:
        return None

    lines.append("基于检索到的函数实现与调用关系:")
    for item in py_defs[:3]:
        name = str(item["name"])
        file = str(item["file"])
        start = int(item["start"])
        lines.append(f"- 函数 {name} 定义于 {file}:{start}")
        snippet = str(item.get("snippet", "")).strip()
        if snippet:
            lines.append("```python")
            lines.append(snippet)
            lines.append("```")
        calls = _find_call_sites(workspace, name, limit=8)
        if calls:
            lines.append("  相关调用:")
            lines.extend([f"  - {c}" for c in calls])

    for item in sh_defs[:3]:
        name = str(item["name"])
        file = str(item["file"])
        start = int(item["start"])
        lines.append(f"- Shell 函数 {name} 定义于 {file}:{start}")
        snippet = str(item.get("snippet", "")).strip()
        if snippet:
            lines.append("```bash")
            lines.append(snippet)
            lines.append("```")
        calls = _find_shell_call_sites(workspace, name, limit=8)
        if calls:
            lines.append("  相关调用:")
            lines.extend([f"  - {c}" for c in calls])

    return "\n".join(lines)
