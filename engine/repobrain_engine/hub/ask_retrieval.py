"""Code retrieval helpers for the ask pipeline.

Lightweight AST/regex code evidence builders used by ``ask_pipeline`` to gather
function definitions, call sites, and blueprint registrations directly from the
workspace.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Iterator
from pathlib import Path

from repobrain_engine.hub._universal_lexer import strip_comments_and_strings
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
_SHELL_CALL_PREFIX = (
    r"(?:^|[;&|(])\s*(?:(?:if|then|elif|else|while|until|do|time|!|\{)\s+)*"
    r"(?:[A-Za-z_]\w*=[^\s;&|()]*\s+)*"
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


def _iter_python_files(workspace: Path) -> list[Path]:
    """Collect python files under workspace with lightweight skip rules."""
    files = [p for p in _walk_workspace(workspace) if p.name.endswith(".py")]
    files.sort(key=lambda p: p.relative_to(workspace).as_posix())
    return files


def _iter_shell_sources(workspace: Path) -> Iterator[tuple[Path, bytes]]:
    """Discover and read each script through the same bounded, regular-file handle."""
    for path in _walk_workspace(workspace):
        data = _read_shell_source(workspace, path)
        if data is not None:
            yield path, data


def _iter_shell_files(workspace: Path) -> list[Path]:
    """Collect shell script paths for callers of the pipeline helpers."""
    return [path for path, _ in _iter_shell_sources(workspace)]


def _shell_lines(data: bytes) -> tuple[list[str], list[str]]:
    """Keep display text aligned with shell code, including for extensionless scripts."""
    source = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    masked = strip_comments_and_strings(source, "script.sh")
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


def _has_candidate(source: str, targets: set[str], *, shell: bool) -> bool:
    folded = source.lower()
    if any(name in folded for name in targets):
        return True
    # Python normalizes identifiers before exposing the AST name.
    if shell or source.isascii() or "def" not in source:
        return False
    normalized = unicodedata.normalize("NFKC", source).lower()
    return any(name in normalized for name in targets)


def _candidates(
    workspace: Path, files: list[Path], targets: set[str], *, shell: bool = False,
) -> Iterator[tuple[Path, str, list[str]]]:
    for path in files:
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not _has_candidate(source, targets, shell=shell):
            continue
        yield path, source, source.splitlines()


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


def _find_function_defs(
    workspace: Path, identifiers: list[str], *, files: list[Path] | None = None, sites: _CallSites | None = None,
) -> list[dict[str, object]]:
    """Find function definitions matching identifiers.

    Results are prioritized: matches in files whose stem contains an
    identifier are ranked first (the actual module, not a wrapper).

    .. deprecated::
        Legacy function using AST parsing. The new ask pipeline uses
        LLM-based analysis via ``agents/*.md``.
    """
    import ast as _ast  # lazy import for legacy path

    if not identifiers:
        return []
    targets = {x.lower() for x in identifiers}
    matches: list[dict[str, object]] = []
    if files is None:
        files = _iter_python_files(workspace)
    for fpath, source, lines in _candidates(workspace, files, targets):
        if "def" not in source and (sites is None or "(" not in source):
            continue
        try:
            tree = _ast.parse(source)
        except (OSError, SyntaxError, ValueError):
            continue
        if sites is not None:
            sites.collect_ast(fpath.relative_to(workspace), lines, tree)
        if "def" not in source:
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


def _single_name_sites(workspace: Path, name: str, limit: int, *, shell: bool) -> list[str]:
    """Use the same filters for standalone lookups and batched retrieval."""
    if not name or limit <= 0:
        return []
    sites = _CallSites([name], limit, shell=shell, exact=True)
    if shell:
        for path, data in _iter_shell_sources(workspace):
            raw_text = data.decode("utf-8", errors="replace")
            if name not in raw_text:
                continue
            lines, masked = _shell_lines(data)
            sites.collect(path.relative_to(workspace), lines, masked)
            if len(sites.calls.get(name, ())) >= sites.limit:
                break
        return sites.calls.get(name, [])

    import ast as _ast

    for path in _iter_python_files(workspace):
        try:
            rel = path.relative_to(workspace)
            source = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        if name not in source and (source.isascii() or name not in unicodedata.normalize("NFKC", source)):
            continue
        try:
            tree = _ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        sites.collect_ast(rel, source.splitlines(), tree)
        if len(sites.calls.get(name, ())) >= sites.limit:
            break
    return sites.calls.get(name, [])


def _find_call_sites(workspace: Path, func_name: str, limit: int = 12) -> list[str]:
    """Find call sites for a function name."""
    return _single_name_sites(workspace, func_name, limit, shell=False)


def _find_shell_function_defs(
    workspace: Path,
    identifiers: list[str],
    *,
    sources: list[tuple[Path, bytes]] | None = None,
    sites: _CallSites | None = None,
) -> list[dict[str, object]]:
    """Find shell function definitions matching identifiers."""
    if not identifiers:
        return []
    targets = {x.lower() for x in identifiers}
    matches: list[dict[str, object]] = []
    shell_sources = _iter_shell_sources(workspace) if sources is None else sources

    for fpath, data in shell_sources:
        raw_text = data.decode("utf-8", errors="replace")
        if not _has_candidate(raw_text, targets, shell=True):
            continue
        lines, masked = _shell_lines(data)
        if sites is not None:
            sites.collect(fpath.relative_to(workspace), lines, masked)
        if len(matches) >= 6:
            continue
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
                if sites is None:
                    return matches
                break
    return matches


def _find_shell_call_sites(workspace: Path, func_name: str, limit: int = 12) -> list[str]:
    """Find shell call sites for a function name."""
    return _single_name_sites(workspace, func_name, limit, shell=True)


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

    py_files: list[Path] = []
    sh_sources: list[tuple[Path, bytes]] = []
    for path in _walk_workspace(workspace):
        if path.name.endswith(".py"):
            py_files.append(path)
        data = _read_shell_source(workspace, path)
        if data is not None:
            sh_sources.append((path, data))
    # Use the same workspace-relative path order as _iter_python_files so the
    # Ask call sites agree with the standalone query before the result cap.
    py_files.sort(key=lambda p: p.relative_to(workspace).as_posix())
    py_sites = _CallSites(identifiers, limit=8)
    sh_sites = _CallSites(identifiers, limit=8, shell=True)
    py_defs = _find_function_defs(workspace, identifiers, files=py_files, sites=py_sites)
    sh_defs = _find_shell_function_defs(workspace, identifiers, sources=sh_sources, sites=sh_sites)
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
        calls = py_sites.calls.get(name)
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
        calls = sh_sites.calls.get(name)
        if calls:
            lines.append("  相关调用:")
            lines.extend([f"  - {c}" for c in calls])

    return "\n".join(lines)
