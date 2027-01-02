"""Find source definitions, call sites and registrations for local Ask evidence."""
from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator
from pathlib import Path

from repobrain_engine.hub.ask_call_sites import (
    _CallSites,
    _iter_python_files,
    _iter_shell_sources,
    _match_shell_function_def,
    _read_shell_source,
    _shell_lines,
    _sort_python_files,
    _walk_workspace,
)
from repobrain_engine.hub.storage import knowledge_root
from repobrain_engine.hub.working_context import current_working_context


def _iter_shell_files(workspace: Path) -> list[Path]:
    """Collect shell script paths for callers of the pipeline helpers."""
    return [path for path, _ in _iter_shell_sources(workspace)]


def _has_candidate(source: str, targets: set[str], *, shell: bool) -> bool:
    folded = source.lower()
    if any(name in folded for name in targets):
        return True
    # Python normalizes identifiers before exposing the AST name.
    if shell or source.isascii():
        return False
    normalized = unicodedata.normalize("NFKC", source).lower()
    return any(name in normalized for name in targets)


def _python_source_lines(source: str) -> list[str]:
    """Split normalized source on physical Python line boundaries only."""
    return source.removesuffix("\n").split("\n") if source else []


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
        yield path, source, _python_source_lines(source)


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
        sites.collect_ast(rel, _python_source_lines(source), tree)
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
    _sort_python_files(workspace, py_files)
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
