"""Deterministic artifact builders and formatters for the refresh pipeline."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from repobrain_engine.hub._constants import (
    SOURCE_CODE_EXTS,
    WORKSPACE_ROOT_MODULE_ID,
)
from repobrain_engine.hub.contracts import ModuleRegistryEntry, RefreshStatus
from repobrain_engine.hub.storage import atomic_write_text, knowledge_root


def _write_host_runner_git_insights(workspace: Path) -> Path:
    """Write a deterministic git insights doc for host-runner mode."""
    from repobrain_engine.hub.scanner import extract_git_insights

    git_data = extract_git_insights(workspace)
    modules_dir = knowledge_root(workspace) / "modules"
    modules_dir.mkdir(parents=True, exist_ok=True)
    doc_path = modules_dir / "_git_insights.md"
    content = (
        "# Git Insights\n\n"
        "_Generated in host-runner mode without an API key. This is the "
        "pre-extracted git data; no LLM narration was applied._\n\n"
        f"{git_data.strip()}\n"
    )
    atomic_write_text(doc_path, content)
    return doc_path


def _build_module_registry_entries(
    workspace: Path,
    status: RefreshStatus,
) -> list[ModuleRegistryEntry]:
    """Build lightweight module routing entries from detected workspace modules."""
    from repobrain_engine.hub.scanner import (
        detect_modules,
        list_root_module_files,
        resolve_module_path,
    )

    entries: list[ModuleRegistryEntry] = []
    for module_name in detect_modules(workspace):
        module_path = resolve_module_path(workspace, module_name)
        if module_name == WORKSPACE_ROOT_MODULE_ID:
            top_paths = [path.name for path in list_root_module_files(workspace)[:8]]
        else:
            top_paths = _list_module_files(module_path).splitlines()[:8]
        keywords = _tokenize_text(_module_display_name(module_name))
        if module_name == WORKSPACE_ROOT_MODULE_ID:
            for rel_path in top_paths:
                keywords.extend(_tokenize_text(rel_path.replace(".", " ")))
        summary = _module_display_name(module_name)

        entries.append(
            ModuleRegistryEntry(
                module=module_name,
                keywords=keywords[:12],
                top_paths=[
                    path.removeprefix("- ").strip()
                    for path in top_paths
                    if path.strip()
                ],
                status=status.modules.get(module_name, "failed"),
                summary=summary,
            )
        )
    return sorted(entries, key=lambda entry: entry.module)


def _render_module_registry_markdown(entries: list[ModuleRegistryEntry]) -> str:
    """Render registry entries into a compact Markdown overview."""
    lines = ["# Module Registry", ""]
    for entry in entries:
        tags = ", ".join(entry.keywords[:8]) if entry.keywords else entry.summary
        lines.append(f"- **{_module_display_name(entry.module)}** ({entry.status}): {tags}")
        if entry.summary:
            lines.append(f"  Summary: {entry.summary}")
    return "\n".join(lines).strip() + "\n"


def _module_display_name(module_name: str) -> str:
    """Return a human-readable module label for docs and routing summaries."""
    if module_name == WORKSPACE_ROOT_MODULE_ID:
        return "workspace root"
    return module_name.replace("_", " ")


def _tokenize_text(text: str) -> list[str]:
    """Tokenize free-form text into routing-friendly lowercase keywords."""
    stop_words = {
        "the", "and", "for", "with", "from", "this", "that",
        "into", "uses", "used", "module", "project", "file",
        "files", "code", "data", "path", "paths", "json",
        "python", "function", "class",
    }
    tokens = re.findall(r"[a-zA-Z0-9_]{3,}", text.lower())
    return [token for token in tokens if token not in stop_words]


def _format_scan_report(report) -> str:
    """Format a ScanReport into a prompt string."""
    lines = [f"Project root: {report.root}"]

    if report.languages:
        lines.append("\nLanguages (file count):")
        for lang, count in list(report.languages.items())[:10]:
            lines.append(f"  - {lang}: {count}")

    if report.frameworks:
        lines.append("\nFrameworks/Tools detected:")
        for fw in report.frameworks:
            lines.append(f"  - {fw}")

    if report.top_dirs:
        lines.append(f"\nTop-level directories: {', '.join(report.top_dirs)}")

    lines.append(f"\nTotal files: {report.file_count}")
    lines.append(f"Scan elapsed seconds: {report.scan_elapsed_seconds:.2f}")
    lines.append(f"Scan timed out: {report.timed_out}")
    if report.scan_stopped_reason:
        lines.append(f"Scan stop reason: {report.scan_stopped_reason}")
    lines.append(f"Has tests: {report.has_tests}")
    lines.append(f"Has CI: {report.has_ci}")
    lines.append(f"Has Docker: {report.has_docker}")
    if report.type_distribution:
        lines.append("\nFile types:")
        for ftype, count in report.type_distribution.items():
            lines.append(f"  - {ftype}: {count}")
    lines.append(f"Unreadable files: {report.unreadable_files}")
    lines.append(f"Oversized files: {report.oversized_files}")

    if report.readme_snippet:
        lines.append(f"\nREADME excerpt:\n{report.readme_snippet}")

    if report.scanned_file_samples:
        lines.append("\nScanned file samples:")
        for rel in report.scanned_file_samples[:30]:
            lines.append(f"  - {rel}")

    if report.config_contents:
        lines.append("\n--- Configuration files (actual content) ---")
        for name, content in report.config_contents.items():
            lines.append(f"\n### {name}\n```\n{content}\n```")

    if report.entry_points:
        lines.append("\n--- Entry point files (first lines) ---")
        for name, content in report.entry_points.items():
            lines.append(f"\n### {name}\n```\n{content}\n```")

    if report.git_summary:
        lines.append(f"\n--- Git activity ---\n{report.git_summary}")

    return "\n".join(lines)


def _export_normalized_graph_store(rb_dir: Path, graph: dict[str, Any]) -> None:
    """Export knowledge graph into normalized JSONL graph store files."""
    graph_dir = rb_dir / "graph"
    graph_dir.mkdir(parents=True, exist_ok=True)

    nodes = graph.get("nodes", [])
    edges = graph.get("edges", [])
    if not isinstance(nodes, list):
        nodes = []
    if not isinstance(edges, list):
        edges = []

    retrieval_id = str(graph.get("created_at_utc", "")) or "refresh-knowledge-graph"
    tool_name = "refresh_pipeline"

    nodes_lines: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        nodes_lines.append(
            json.dumps(
                {
                    "schema": "repobrain-graph-node-v1",
                    "retrieval_id": retrieval_id,
                    "tool_name": tool_name,
                    "node": node,
                },
                ensure_ascii=False,
            )
        )
    atomic_write_text(
        graph_dir / "nodes.jsonl",
        ("\n".join(nodes_lines) + "\n") if nodes_lines else "",
    )

    edges_lines: list[str] = []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        edges_lines.append(
            json.dumps(
                {
                    "schema": "repobrain-graph-edge-v1",
                    "retrieval_id": retrieval_id,
                    "tool_name": tool_name,
                    "edge": edge,
                },
                ensure_ascii=False,
            )
        )
    atomic_write_text(
        graph_dir / "edges.jsonl",
        ("\n".join(edges_lines) + "\n") if edges_lines else "",
    )


def _get_head_sha(workspace: Path) -> str | None:
    """Get the current HEAD commit SHA."""
    from repobrain_engine.hub._utils import run_git

    try:
        result = run_git(["rev-parse", "HEAD"], cwd=workspace)
        if result.returncode == 0:
            return result.stdout.strip()
    except FileNotFoundError:
        pass
    return None


def _build_non_code_indexes(report) -> tuple[str, str, str]:
    """Build document/data/media markdown indexes from scan metadata."""
    docs: list[str] = []
    data: list[str] = []
    media: list[str] = []
    for rel, meta in report.file_metadata.items():
        ftype = str(meta.get("type", "other"))
        size = int(meta.get("size", 0))
        mime = str(meta.get("mime", "unknown"))
        line = f"- {rel} ({size} bytes, {mime})"
        if ftype == "documentation":
            docs.append(line)
        elif ftype == "data":
            data.append(line)
        elif ftype == "media":
            media.append(line)

    def _render(title: str, items: list[str]) -> str:
        if not items:
            return f"# {title}\n\n(none)\n"
        body = "\n".join(items[:200])
        if len(items) > 200:
            body += f"\n- ... ({len(items) - 200} more)"
        return f"# {title}\n\n{body}\n"

    return (
        _render("Document Index", docs),
        _render("Data Overview", data),
        _render("Media Manifest", media),
    )


def _build_scan_payload(report) -> dict[str, object]:
    """Build a JSON-serializable scan payload for traceability."""
    return {
        "root": str(report.root),
        "file_count": int(report.file_count),
        "walked_file_count": int(report.walked_file_count),
        "languages": dict(report.languages),
        "frameworks": list(report.frameworks),
        "type_distribution": dict(report.type_distribution),
        "timed_out": bool(report.timed_out),
        "scan_elapsed_seconds": float(report.scan_elapsed_seconds),
        "scan_stopped_reason": str(report.scan_stopped_reason or ""),
        "scanned_file_samples": list(report.scanned_file_samples),
        "changed_files": list(report.changed_files),
        "unreadable_files": int(report.unreadable_files),
        "oversized_files": int(report.oversized_files),
        "binary_files": int(report.binary_files),
    }


def _build_fallback_map_md(workspace: Path) -> str:
    """Build a basic map.md without LLM, from agent.md file listing."""
    from repobrain_engine.hub.scanner import detect_modules, resolve_module_path

    modules = detect_modules(workspace)
    if not modules:
        return "# Module Map\n\n(No modules detected)\n"

    lines = ["# Module Map\n"]
    agents_dir = knowledge_root(workspace) / "agents"

    for mod in modules:
        mod_path = resolve_module_path(workspace, mod)
        try:
            rel_dir = str(mod_path.relative_to(workspace))
        except ValueError:
            rel_dir = mod

        lines.append(f"## {mod}")
        lines.append(f"**Path:** `{rel_dir}/`")

        agent_md = agents_dir / f"{mod}.md" if agents_dir.exists() else None
        if agent_md and agent_md.is_file():
            try:
                first_lines = agent_md.read_text(encoding="utf-8").splitlines()[:3]
                desc = " ".join(line.strip("#").strip() for line in first_lines if line.strip())
                if desc:
                    lines.append(f"**Description:** {desc[:200]}")
            except OSError:
                pass

        lines.append("")

    return "\n".join(lines)


def _list_module_files(mod_path: Path) -> str:
    """List source files in a module directory for evidence."""
    if not mod_path.is_dir():
        return ""
    files: list[str] = []
    try:
        for f in sorted(mod_path.rglob("*")):
            if (
                f.is_file()
                and f.suffix.lower() in SOURCE_CODE_EXTS
                and "__pycache__" not in str(f)
            ):
                files.append(f"- {f.relative_to(mod_path)}")
    except OSError:
        pass
    return "\n".join(files[:50])


def _build_fallback_conventions(report) -> str:
    """Build minimal conventions content when refresh runs in scan-only mode."""
    languages = ", ".join(report.languages.keys()) if report.languages else "unknown"
    frameworks = ", ".join(report.frameworks) if report.frameworks else "none"
    return (
        "# Project Conventions (Scan-Only)\n\n"
        "This file was generated in scan-only mode without LLM analysis.\n\n"
        f"- Languages: {languages}\n"
        f"- Frameworks: {frameworks}\n"
        f"- File count: {report.file_count}\n"
        f"- Scan elapsed: {report.scan_elapsed_seconds:.2f}s\n"
        f"- Timed out: {report.timed_out}\n"
        f"- Stop reason: {report.scan_stopped_reason or 'completed'}\n"
    )
