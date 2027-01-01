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
    affected = set(affected_group_ids)
    if len(affected) != len(affected_group_ids) or not group_states.keys() <= affected:
        raise IncrementalExecutionError("Execution checkpoints disagree with the approved groups.")

    def checkpoint(group_id, state, reason="", digest=None):
        # No await between recording a checkpoint and persisting it. All
        # checkpoints are serialized by this event loop, including cancellation.
        group_states[group_id] = {"state": state, "reason": reason, "digest": digest}
        atomic_write_json(execution_path, execution)
        status.groups[group_id] = state
        if state == "success" and status.head_sha:
            status.group_head_shas[group_id] = status.head_sha

    entries = _entry_lookup(workspace, snapshot, model, affected) if affected else {}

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
            if (isinstance(previous, dict) and previous.get("state") == "success"
                    and validate_group_document(out_path)
                    and hashlib.sha256(out_path.read_bytes()).hexdigest() == previous.get("digest")):
                status.groups[group_id] = "success"
                if status.head_sha:
                    status.group_head_shas[group_id] = status.head_sha
                return
            if group_id not in entries:
                raise IncrementalExecutionError(f"Affected group is not executable at target HEAD: {group_id}")
            module, group, agent = entries[group_id]
            await generate_group(
                workspace, out_path, module=module, group_name=group_name,
                group=group, agent=agent, status=status, semaphore=semaphore,
            )
            checkpoint(group_id, "success", digest=hashlib.sha256(out_path.read_bytes()).hexdigest())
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
    from repobrain_engine.hub.scanner import (
        extract_git_insights,
        extract_structure,
        full_scan,
    )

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
        _write_host_runner_git_insights(workspace, extract_git_insights(workspace))
        checkpoint("git_insights")


def _patch_knowledge_graph(
    current_path: Path,
    target_graph: Mapping[str, object],
    changed_paths: set[str],
) -> dict[str, object]:
    """Keep compatible annotations, using only the target inventory and edges."""
    from .knowledge_graph import validate_graph

    validate_graph(target_graph)
    current = read_json_object(current_path)
    # A missing or damaged cache is rebuilt from the complete fresh graph.
    if current is None:
        return dict(target_graph)
    try:
        validate_graph(current)
    except ValueError:
        return dict(target_graph)

    previous = {node["id"]: node for node in current["nodes"]}
    nodes = []
    for node in target_graph["nodes"]:
        key = node["id"]
        old = previous.get(key)
        if (old and key.startswith(("file:", "symbol:"))
                and old["type"] == node["type"] and old.get("label") == node.get("label")
                and ("semantic_adapter" in old) == ("semantic_adapter" in node)
                and not any(key == f"file:{p}" or key.startswith(f"symbol:{p}:") for p in changed_paths)):
            node = {**old, **node}
        nodes.append(node)
    return {**target_graph, "nodes": nodes}


def _append_convention_change_entry(root: Path, changes: list[ChangeRecord]) -> None:
    """Record only convention-relevant committed changes without rewriting old entries."""
    path = root / "convention_entries.json"
    markdown = root / "conventions.md"

    def render(rows: list[dict]) -> str:
        lines = ["# Project Conventions", ""]
        for row in rows:
            if content := row["content"].strip():
                lines.extend((content, ""))
        return "\n".join(lines)

    try:
        previous = markdown.read_text(encoding="utf-8")
    except FileNotFoundError:
        previous = ""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        entries = [{"id": "baseline", "content": previous, "evidence_files": []}]
    else:
        try:
            entries = json.loads(raw)
            if not isinstance(entries, list) or not entries:
                raise ValueError("expected a non-empty list")
            seen = set()
            for index, entry in enumerate(entries):
                if (not isinstance(entry, dict)
                        or not isinstance(entry.get("id"), str) or not entry["id"].strip()
                        or entry["id"] in seen
                        or not isinstance(entry.get("content"), str)
                        or not isinstance(entry.get("evidence_files"), list)
                        or not all(isinstance(item, str) and item.strip() for item in entry["evidence_files"])):
                    raise ValueError(f"invalid or duplicate entry at index {index}")
                seen.add(entry["id"])
            json.dumps(entries, ensure_ascii=False, allow_nan=False).encode("utf-8")
            # Refuse stale metadata left by a full rebuild or a manual edit.
            if previous.strip() and previous.strip() not in (
                render(entries).strip(), entries[0]["content"].strip()
            ):
                raise ValueError("history does not match conventions.md")
        except (ValueError, RecursionError) as exc:
            raise IncrementalExecutionError(
                f"Invalid {path}: {exc}. Restore convention_entries.json or move it "
                "aside to rebuild from the existing conventions.md."
            ) from exc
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
    atomic_write_text(markdown, render(entries))
