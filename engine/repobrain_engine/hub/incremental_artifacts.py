"""Execution and deterministic artifact patching for incremental refresh."""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Iterable, Mapping
from pathlib import Path

from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    knowledge_root,
)

from .contracts import ChangeRecord, RefreshStatus
from .refresh_execution import generate_group, group_concurrency, run_all_groups
from .refresh_lifecycle import read_json_object
from .refresh_state import _mark_module_failure, failure_reason


class IncrementalExecutionError(RuntimeError):
    """Raised when an approved Agent group cannot be executed safely."""


def _entry_lookup(
    workspace: Path, snapshot: Mapping[str, object], model: object, affected: set[str],
) -> dict[str, tuple[str, object, object]]:
    from repobrain_engine.hub.agents import build_refresh_module_swarm_v2

    by_identity = {
        (str(entry.get("module", "")), str(entry.get("group_name", ""))): group_id
        for group_id, entry in (snapshot.get("groups", {}) or {}).items()
        if group_id in affected
    }
    result: dict[str, tuple[str, object, object]] = {}
    modules = sorted({module for module, _ in by_identity})
    for module, group_entries in build_refresh_module_swarm_v2(model, workspace, modules_filter=modules):
        for group_name, group, agent in group_entries:
            group_id = by_identity.get((module, group_name))
            if group_id:
                result[group_id] = (module, group, agent)
    return result


async def execute_affected_groups(
    workspace: Path,
    snapshot: Mapping[str, object],
    affected_group_ids: list[str],
    model: object,
    status: RefreshStatus,
) -> None:
    """Run only approved groups and write their stable artifact paths."""
    from .group_facts import validate_group_document

    root = knowledge_root(workspace)
    groups = snapshot.get("groups", {}) or {}
    semaphore = asyncio.Semaphore(group_concurrency()[1])
    execution_path = root / "execution.json"
    execution = read_json_object(execution_path) or {}
    group_states = execution.get("group_states")
    if not isinstance(group_states, dict):
        group_states = execution["group_states"] = {}

    def checkpoint(group_id, state, reason="", digest=None):
        # No await between recording a checkpoint and persisting it. All
        # checkpoints are serialized by this event loop, including cancellation.
        group_states[group_id] = {"state": state, "reason": reason, "digest": digest}
        atomic_write_json(execution_path, execution)
        status.groups[group_id] = state
        if state == "success" and status.head_sha:
            status.group_head_shas[group_id] = status.head_sha

    entries = _entry_lookup(workspace, snapshot, model, set(affected_group_ids)) if affected_group_ids else {}

    async def run_one(group_id: str) -> None:
        previous = group_states.get(group_id, {})
        entry = groups.get(group_id)
        if entry is None:
            # Removed groups need only orphan cleanup, no model execution.
            checkpoint(group_id, "skipped")
            return
        module = str(entry.get("module", ""))
        group_name = str(entry.get("group_name", group_id))
        try:
            out_path = root / entry["artifact_path"]
            if not out_path.resolve().is_relative_to(root.resolve() / "agents"):
                raise IncrementalExecutionError(f"Invalid group artifact path for {group_id}.")
            if (
                isinstance(previous, dict)
                and previous.get("state") == "success"
                and validate_group_document(out_path)
            ):
                saved = out_path.read_text(encoding="utf-8")
                if hashlib.sha256(saved.encode()).hexdigest() == previous.get("digest"):
                    status.groups[group_id] = "success"
                    return
            if group_id not in entries:
                raise IncrementalExecutionError(f"Affected group is not executable at target HEAD: {group_id}")
            module, group, agent = entries[group_id]
            content = await generate_group(
                workspace, out_path, module=module, group_name=group_name,
                group=group, agent=agent, status=status, semaphore=semaphore,
            )
            checkpoint(group_id, "success", digest=hashlib.sha256(content.encode()).hexdigest())
        except (Exception, asyncio.CancelledError) as exc:
            reason = failure_reason(exc)
            status.groups[group_id] = "failed"
            _mark_module_failure(status, module, group_name, reason, "failed")
            checkpoint(group_id, "failed", reason)
            raise

    await run_all_groups(run_one(group_id) for group_id in affected_group_ids)
    _remove_orphan_agent_docs(root, snapshot)


def _remove_orphan_agent_docs(root: Path, snapshot: Mapping[str, object]) -> None:
    agents_dir = root / "agents"
    if not agents_dir.is_dir():
        return
    valid = {
        (root / str(entry.get("artifact_path", ""))).resolve()
        for entry in (snapshot.get("groups", {}) or {}).values()
        if isinstance(entry, dict) and entry.get("artifact_path")
    }
    for path in sorted(agents_dir.rglob("*.md")):
        if path.name != "_git_insights.md" and path.resolve() not in valid:
            path.unlink()
    for directory in sorted((path for path in agents_dir.rglob("*") if path.is_dir()), reverse=True):
        if not any(directory.iterdir()):
            directory.rmdir()


def render_incremental_map(root: Path, snapshot: Mapping[str, object]) -> None:
    """Render deterministic map entries so unchanged groups are not regenerated."""
    entries: list[dict[str, object]] = []
    for group_id, group in sorted((snapshot.get("groups", {}) or {}).items()):
        if not isinstance(group, dict) or not group.get("artifact_path"):
            raise IncrementalExecutionError(f"Missing group metadata for {group_id}.")
        artifact = root / str(group["artifact_path"])
        if not artifact.resolve().is_relative_to(root.resolve() / "agents"):
            raise IncrementalExecutionError(f"Invalid group artifact path for {group_id}.")
        content = artifact.read_text(encoding="utf-8")
        if not content.strip():
            raise IncrementalExecutionError(f"Empty knowledge document for {group_id}.")
        summary = next((line.strip("# ") for line in content.splitlines() if line.strip()), "")
        entries.append(
            {
                "group_id": group_id,
                "module": group.get("module", ""),
                "group_name": group.get("group_name", ""),
                "artifact_path": group.get("artifact_path", ""),
                "files": group.get("files", []),
                "summary": summary[:500],
            }
        )
    atomic_write_text(
        root / "map_entries.json",
        json.dumps(entries, ensure_ascii=False, indent=2) + "\n",
    )
    lines = ["# Module Map", ""]
    for entry in entries:
        lines.extend(
            [
                f"## {entry['module']} / {entry['group_name']}",
                f"- Group ID: `{entry['group_id']}`",
                f"- Knowledge: `{entry['artifact_path']}`",
                f"- Files: {', '.join(f'`{path}`' for path in entry['files'])}",
                f"- Summary: {entry['summary'] or '(no summary)'}",
                "",
            ]
        )
    atomic_write_text(root / "map.md", "\n".join(lines))


def update_related_artifacts(
    workspace: Path,
    snapshot: Mapping[str, object],
    changes: list[ChangeRecord],
    artifacts: Iterable[str],
) -> None:
    """Update deterministic artifacts selected by the approved impact plan."""
    from repobrain_engine.hub.knowledge_graph import (
        build_knowledge_graph,
        render_knowledge_graph_markdown,
        render_knowledge_graph_mermaid,
    )
    from repobrain_engine.hub.refresh_artifacts import (
        _build_non_code_indexes,
        _export_normalized_graph_store,
        _write_host_runner_git_insights,
    )
    from repobrain_engine.hub.scanner import extract_structure, full_scan

    selected = set(artifacts)
    root = knowledge_root(workspace)
    routing = ("map.md", "map_entries.json")
    if (root / "execution.json").is_file():
        # If a group is regenerated after an interruption, its journal digest
        # changes. The previously rendered map must then be regenerated too.
        routing += ("execution.json",)
    paths = {
        "agent_docs": routing,
        "map": routing,
        "knowledge_graph": ("knowledge_graph.json", "knowledge_graph.md", "knowledge_graph.mmd", "graph/nodes.jsonl", "graph/edges.jsonl"),
        "structure": ("structure.md",),
        "indexes": ("document_index.md", "data_overview.md", "media_manifest.md"),
        "conventions": ("conventions.md", "convention_entries.json"),
        "git_insights": ("modules/_git_insights.md",),
    }
    progress_path = root / "artifact_progress.json"
    progress = read_json_object(progress_path) or {}
    completed = progress.get("completed", {})
    if not isinstance(completed, dict):
        completed = {}

    def artifact_digest(name: str) -> str | None:
        try:
            content = (root / name).read_bytes()
            if not content and not name.endswith(".jsonl"):
                return None
            return hashlib.sha256(content).hexdigest()
        except OSError:
            return None

    for artifact in list(selected):
        expected = completed.get(artifact)
        current = {name: artifact_digest(name) for name in paths.get(artifact, ())}
        if current and all(value is not None for value in current.values()) and current == expected:
            selected.remove(artifact)

    def checkpoint(*names: str) -> None:
        for artifact in names:
            if artifact in selected:
                completed[artifact] = {name: artifact_digest(name) for name in paths[artifact]}
        atomic_write_json(progress_path, {"completed": completed})

    if "map" in selected or "agent_docs" in selected:
        render_incremental_map(root, snapshot)
        checkpoint("map", "agent_docs")
    report = None
    if selected & {"knowledge_graph", "indexes"}:
        report = full_scan(workspace)
    if "knowledge_graph" in selected and report is not None:
        target_graph = build_knowledge_graph(workspace, report)
        changed_paths = {
            path
            for change in changes
            for path in (change.path, change.old_path)
            if path
        }
        graph = _patch_knowledge_graph(
            root / "knowledge_graph.json",
            target_graph,
            changed_paths,
        )
        atomic_write_json(root / "knowledge_graph.json", graph)
        atomic_write_text(root / "knowledge_graph.md", render_knowledge_graph_markdown(graph))
        atomic_write_text(root / "knowledge_graph.mmd", render_knowledge_graph_mermaid(graph))
        _export_normalized_graph_store(root, graph)
        checkpoint("knowledge_graph")
    if "structure" in selected:
        atomic_write_text(root / "structure.md", extract_structure(workspace))
        checkpoint("structure")
    if "indexes" in selected and report is not None:
        docs, data, media = _build_non_code_indexes(report)
        atomic_write_text(root / "document_index.md", docs)
        atomic_write_text(root / "data_overview.md", data)
        atomic_write_text(root / "media_manifest.md", media)
        checkpoint("indexes")
    if "conventions" in selected:
        _append_convention_change_entry(root, changes)
        checkpoint("conventions")
    if "git_insights" in selected:
        _write_host_runner_git_insights(workspace)
        checkpoint("git_insights")


def _patch_knowledge_graph(
    current_path: Path,
    target_graph: Mapping[str, object],
    changed_paths: set[str],
) -> dict[str, object]:
    """Patch changed file/symbol subgraphs while preserving unrelated nodes."""
    try:
        current = json.loads(current_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return dict(target_graph)
    if not isinstance(current, dict):
        return dict(target_graph)

    def changed_node(node_id: str) -> bool:
        for path in changed_paths:
            if node_id == f"file:{path}" or node_id.startswith(f"symbol:{path}:"):
                return True
        return False

    current_nodes = [node for node in current.get("nodes", []) if isinstance(node, dict)]
    target_nodes = [node for node in target_graph.get("nodes", []) if isinstance(node, dict)]
    current_edges = [edge for edge in current.get("edges", []) if isinstance(edge, dict)]
    target_edges = [edge for edge in target_graph.get("edges", []) if isinstance(edge, dict)]

    # Global/module metadata is cheap and deterministic; file and symbol nodes
    # are the knowledge-bearing units patched only for changed paths.
    preserved_nodes = {
        str(node.get("id", "")): node
        for node in current_nodes
        if str(node.get("id", "")).startswith(("file:", "symbol:"))
        and not changed_node(str(node.get("id", "")))
    }
    target_by_id = {str(node.get("id", "")): node for node in target_nodes}
    merged_nodes: dict[str, dict[str, object]] = {
        node_id: node for node_id, node in target_by_id.items()
        if not node_id.startswith(("file:", "symbol:"))
    }
    merged_nodes.update(preserved_nodes)
    for node_id, node in target_by_id.items():
        if changed_node(node_id):
            merged_nodes[node_id] = node

    preserved_edges = [
        edge
        for edge in current_edges
        if not changed_node(str(edge.get("from", "")))
        and not changed_node(str(edge.get("to", "")))
        and str(edge.get("type", "")) not in {"uses_language", "uses_framework", "contains"}
    ]
    target_patch_edges = [
        edge
        for edge in target_edges
        if changed_node(str(edge.get("from", "")))
        or changed_node(str(edge.get("to", "")))
        or str(edge.get("type", "")) in {"uses_language", "uses_framework", "contains"}
    ]
    edge_map: dict[str, dict[str, object]] = {}
    for edge in [*preserved_edges, *target_patch_edges]:
        key = json.dumps(edge, sort_keys=True, ensure_ascii=False)
        edge_map[key] = edge

    result = dict(target_graph)
    result["nodes"] = [merged_nodes[key] for key in sorted(merged_nodes)]
    result["edges"] = [edge_map[key] for key in sorted(edge_map)]
    return result


def _append_convention_change_entry(root: Path, changes: list[ChangeRecord]) -> None:
    """Record only convention-relevant committed changes without rewriting old entries."""
    path = root / "convention_entries.json"
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            entries = []
    except (OSError, ValueError, TypeError):
        baseline = ""
        try:
            baseline = (root / "conventions.md").read_text(encoding="utf-8")
        except OSError:
            pass
        entries = [{"id": "baseline", "content": baseline, "evidence_files": []}]
    relevant = sorted({change.path for change in changes})
    entry_id = "commit:" + hashlib.sha256("\n".join(relevant).encode("utf-8")).hexdigest()[:12]
    entries = [entry for entry in entries if entry.get("id") != entry_id]
    entries.append(
        {
            "id": entry_id,
            "content": "Configuration evidence changed; re-check conventions backed by: " + ", ".join(relevant),
            "evidence_files": relevant,
        }
    )
    atomic_write_json(path, entries)
    rendered = ["# Project Conventions", ""]
    for entry in entries:
        content = str(entry.get("content", "")).strip()
        if content:
            rendered.append(content)
            rendered.append("")
    atomic_write_text(root / "conventions.md", "\n".join(rendered))
