"""Refresh pipeline — scan the project and generate knowledge artifacts.

Orchestrates generation lifecycle, retry/concurrency, and stage execution.
State/resume tracking lives in :mod:`refresh_state` and deterministic artifact
builders live in :mod:`refresh_artifacts`.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from repobrain_engine.hub.contracts import RefreshStatus
from repobrain_engine.hub.refresh_artifacts import (  # noqa: F401
    _build_fallback_conventions,
    _build_module_registry_entries,
    _build_non_code_indexes,
    _build_scan_payload,
    _export_normalized_graph_store,
    _format_scan_report,
    _get_head_sha,
    _list_module_files,
    _module_display_name,
    _render_module_registry_markdown,
    _tokenize_text,
    _write_host_runner_git_insights,
    sanitize_scan_report,
)
from repobrain_engine.hub.refresh_state import (  # noqa: F401
    _agent_md_path,
    _aggregate_states,
    _combine_states,
    _extract_result_usage,
    _filter_completed_groups_for_head,
    _group_key,
    _load_previous_refresh_status,
    _mark_group_completion,
    _mark_module_failure,
    _mark_stage_failure,
    _previous_group_success_at_head,
    _record_stage_usage,
    _refresh_artifact_valid,
    _write_refresh_status,
    failure_reason,
    refresh_stage,
)
from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    knowledge_root,
)

from ._utils import committed_inputs, redact_secrets
from .generation_snapshot import _committed_blob_hashes, check_group_paths
from .refresh_execution import (
    DEFAULT_HOST_TIMEOUT_SECONDS,
    MODULE_TIMEOUT_OVERHEAD_SECONDS,
    _get_retry_config,
    _is_retryable_error,
    _run_concurrently,
    _run_with_retry,
    generate_group,
    group_concurrency,
    module_agent_timeout,
    required_text,
    run_all_groups,
)

__all__ = [
    "DEFAULT_HOST_TIMEOUT_SECONDS",
    "MODULE_TIMEOUT_OVERHEAD_SECONDS",
    "RefreshStatus",
    "_get_retry_config",
    "_is_retryable_error",
    "failure_reason",
    "refresh_pipeline",
    "refresh_stage",
    "sanitize_scan_report",
]


_REPOBRAIN_MANIFEST_VERSION = 1
_REFRESH_INIT_DIRS = (
    "agents",
    "modules",
    "graph",
    "retrieval_graphs",
    "memory",
    "decisions",
    "logs",
)


def _ensure_refresh_workspace_initialized(workspace: Path) -> Path:
    """Create the refresh-owned workspace scaffold without overwriting data."""
    workspace = workspace.expanduser().resolve()
    if not workspace.exists() or not workspace.is_dir():
        raise RuntimeError(
            "Project initialization failed: workspace does not exist or is not a "
            f"directory: {workspace}"
        )

    rb_dir = knowledge_root(workspace)
    if rb_dir.exists() and not rb_dir.is_dir():
        raise RuntimeError(
            "Project initialization failed: .repobrain exists but is not a "
            f"directory: {rb_dir}. Move or remove that file, then rerun refresh."
        )
    rb_dir.mkdir(parents=True, exist_ok=True)

    for dirname in _REFRESH_INIT_DIRS:
        child = rb_dir / dirname
        if child.exists() and not child.is_dir():
            raise RuntimeError(
                "Project initialization failed: expected a directory at "
                f"{child}, but found a file. Move or remove that file, then "
                "rerun refresh."
            )
        child.mkdir(parents=True, exist_ok=True)

    manifest_path = rb_dir / "manifest.json"
    if manifest_path.exists() and not manifest_path.is_file():
        raise RuntimeError(
            "Project initialization failed: .repobrain/manifest.json exists "
            "but is not a file. Move or repair it, then rerun refresh."
        )
    if not manifest_path.exists():
        manifest = {
            "schema_version": _REPOBRAIN_MANIFEST_VERSION,
            "workspace": str(workspace),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "managed_by": "repobrain-refresh",
        }
        atomic_write_json(manifest_path, manifest)

    return rb_dir


@dataclass
class _FullRefresh:
    """One candidate. Checkpoint updates run synchronously on its event loop."""

    workspace: Path
    root: Path
    status: RefreshStatus
    previous: dict
    scan_only: bool
    model: object | None = None
    host: bool = False

    def reuse(self, stage: str, *artifacts: str, allow_empty: bool = False) -> bool:
        old = self.previous.get("stages", {}).get(stage)
        if old != "success" and not (self.scan_only and old == "skipped"):
            return False
        if not all(
            _refresh_artifact_valid(self.root / path, allow_empty=allow_empty)
            for path in artifacts
        ):
            return False
        self.status.stages[stage] = old
        print(f"  → Continuing: preserved {stage}.", file=sys.stderr)
        _write_refresh_status(self.root, self.status)
        return True

    def scan(self):
        from .scanner import ScanReport, full_scan

        if self.reuse("scan", "scan_report.json"):
            try:
                payload = json.loads((self.root / "scan_report.json").read_text(encoding="utf-8"))
                payload["root"] = self.workspace
                defaults = asdict(ScanReport(root=self.workspace))
                if set(payload) != set(defaults):
                    raise ValueError("incomplete saved scan")
                for name, value in payload.items():
                    expected = type(defaults[name])
                    if expected is float:
                        valid = isinstance(value, (int, float)) and not isinstance(value, bool)
                    else:
                        valid = type(value) is expected
                    if not valid:
                        raise ValueError(f"invalid saved scan field: {name}")
                return sanitize_scan_report(ScanReport(**payload))
            except (OSError, ValueError, TypeError):
                self.status.stages.pop("scan", None)
        with refresh_stage(self.root, self.status, "scan"):
            print("[1/8] Scanning project...", file=sys.stderr)
            report = sanitize_scan_report(full_scan(self.workspace))
            payload = asdict(report)
            payload["root"] = str(report.root)
            atomic_write_json(self.root / "scan_report.json", payload)
            return report

    async def conventions(self, report) -> None:
        if self.reuse("conventions", "conventions.md"):
            return
        print("[2/8] Analyzing project conventions...", file=sys.stderr)
        with refresh_stage(
            self.root, self.status, "conventions", collect_failure=True,
            success="skipped" if self.scan_only else "success",
        ):
            if self.scan_only:
                content = _build_fallback_conventions(report)
            else:
                from agents import Runner

                from .agents import (
                    build_refresh_agent,
                    build_single_turn_convention_agent,
                )

                build = build_single_turn_convention_agent if self.host else build_refresh_agent
                result = await _run_with_retry(
                    Runner.run, build(self.model), _format_scan_report(report),
                    timeout=float(os.environ.get("RB_REFRESH_AGENT_TIMEOUT_SECONDS", "300")),
                    context="Conventions swarm", status=self.status, stage="conventions",
                )
                content = required_text(result, "conventions")
            atomic_write_text(self.root / "conventions.md", redact_secrets(content))

    async def local_artifacts(self, report) -> None:
        from .scanner import (
            build_knowledge_graph,
            extract_structure,
            render_knowledge_graph_markdown,
            render_knowledge_graph_mermaid,
        )

        if not self.reuse("structure", "structure.md"):
            with refresh_stage(self.root, self.status, "structure"):
                print("[3/8] Generating structure.md...", file=sys.stderr)
                content = await asyncio.to_thread(extract_structure, self.workspace)
                atomic_write_text(self.root / "structure.md", content)

        graph_paths = (
            "knowledge_graph.json", "knowledge_graph.md", "knowledge_graph.mmd",
            "graph/nodes.jsonl", "graph/edges.jsonl",
        )
        if not self.reuse("knowledge_graph", *graph_paths, allow_empty=True):
            with refresh_stage(self.root, self.status, "knowledge_graph"):
                print("[4/8] Building knowledge graph artifacts...", file=sys.stderr)
                graph = await asyncio.to_thread(build_knowledge_graph, self.workspace, report)
                atomic_write_json(self.root / "knowledge_graph.json", graph)
                _export_normalized_graph_store(self.root, graph)
                atomic_write_text(self.root / "knowledge_graph.md", render_knowledge_graph_markdown(graph))
                atomic_write_text(self.root / "knowledge_graph.mmd", render_knowledge_graph_mermaid(graph))

        index_paths = ("document_index.md", "data_overview.md", "media_manifest.md")
        if not self.reuse("indexes", *index_paths):
            with refresh_stage(self.root, self.status, "indexes"):
                print("[5/8] Writing document/data/media indexes...", file=sys.stderr)
                for name, content in zip(index_paths, _build_non_code_indexes(report), strict=True):
                    atomic_write_text(self.root / name, content)

    async def analyze_group(self, module, entry, count, semaphore) -> None:
        name, group, agent = entry
        path = _agent_md_path(self.root / "agents", module, name, count)
        state = "failed"
        try:
            await generate_group(
                self.workspace, path, module=module, group_name=name,
                group=group, agent=agent, status=self.status, semaphore=semaphore,
            )
            state = "success"
        except (Exception, asyncio.CancelledError) as exc:
            _mark_module_failure(self.status, module, name, failure_reason(exc), "failed")
            self.status.overall_status = "failed"
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            _mark_group_completion(
                self.status, module=module, group_name=name,
                state=state, head_sha=self.status.head_sha,
            )
            _write_refresh_status(self.root, self.status)

    async def module_docs(self, limit: int, semaphore: asyncio.Semaphore) -> None:
        from .agents import build_refresh_module_swarm_v2
        from .scanner import detect_modules

        with refresh_stage(self.root, self.status, "module_docs", collect_failure=True):
            print("[6/8] Module agents learning codebase...", file=sys.stderr)
            entries = build_refresh_module_swarm_v2(self.model, self.workspace)
            expected = {module: [name for name, _, _ in groups] for module, groups in entries}
            check_group_paths(expected)
            # Keep old group progress through interrupted scan/graph stages.
            # Now rebuild it from this run's inventory and validated documents.
            self.status.groups.clear()
            self.status.group_head_shas.clear()
            remaining = _filter_completed_groups_for_head(
                module_entries=entries, previous_status=self.previous,
                current_sha=self.status.head_sha, refresh_status=self.status,
                agents_dir=self.root / "agents",
            )
            _write_refresh_status(self.root, self.status)
            module_slots = asyncio.Semaphore(limit)

            async def run_module(module, groups):
                async with module_slots:
                    await run_all_groups(
                        self.analyze_group(module, entry, len(expected[module]), semaphore)
                        for entry in groups
                    )
                    self.status.modules[module] = _aggregate_states([
                        self.status.groups[_group_key(module, name)] for name in expected[module]
                    ])
                    if self.status.head_sha and self.status.modules[module] == "success":
                        self.status.module_head_shas[module] = self.status.head_sha
                    _write_refresh_status(self.root, self.status)

            await run_all_groups(run_module(*entry) for entry in remaining)
            for module in detect_modules(self.workspace):
                if module not in self.status.modules:
                    _mark_module_failure(self.status, module, None, "module produced no group agents", "failed")
            self.status.stages["module_docs"] = _aggregate_states(
                list(self.status.modules.values()), skipped_state="skipped",
            )

    async def git_insights(self, semaphore: asyncio.Semaphore) -> None:
        if self.reuse("git_insights", "modules/_git_insights.md"):
            return
        with refresh_stage(self.root, self.status, "git_insights", collect_failure=True):
            print("[7/8] Analyzing git history...", file=sys.stderr)
            if self.host:
                from .scanner import extract_git_insights

                data = await asyncio.to_thread(extract_git_insights, self.workspace)
                _write_host_runner_git_insights(self.workspace, data)
            else:
                from agents import Runner

                from .agents import build_refresh_git_agent

                async with semaphore:
                    await _run_with_retry(
                        Runner.run, build_refresh_git_agent(self.model, self.workspace),
                        "Analyze the project's git history and write your git insights document.",
                        max_turns=25, timeout=module_agent_timeout(), context="Git agent",
                        status=self.status, stage="git_insights",
                    )
            if not _refresh_artifact_valid(self.root / "modules/_git_insights.md"):
                raise ValueError("Git insights agent did not save its knowledge document")


async def _refresh_pipeline_into_generation(
    workspace: Path, *, resume: bool = False,
) -> RefreshStatus:
    """Run independent stage pairs and reuse only validated progress."""
    from repobrain_engine.config import get_settings

    from .refresh_lifecycle import scan_only_enabled

    started = time.monotonic()
    root = _ensure_refresh_workspace_initialized(workspace)
    settings = get_settings()
    head = _get_head_sha(workspace)
    previous = _load_previous_refresh_status(root) if resume else {}
    if previous.get("head_sha") != head:
        previous = {}
    status = RefreshStatus(
        refresh_run_id=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"),
        overall_status="partial", head_sha=head,
        stages={
            name: state for name, state in previous.get("stages", {}).items()
            if state in {"success", "skipped"} and name in {
                "scan", "conventions", "structure", "knowledge_graph", "indexes", "git_insights"
            }
        },
        groups=previous.get("groups", {}),
        group_head_shas=previous.get("group_head_shas", {}),
    )
    run = _FullRefresh(workspace, root, status, previous, scan_only_enabled(settings))
    if not run.scan_only:
        from agents import set_tracing_disabled

        from .agents import create_model
        from .host_runner import is_host_runner_model

        module_limit, api_limit = group_concurrency()
        set_tracing_disabled(True)
        run.model = create_model(settings)
        run.host = is_host_runner_model(run.model)
        if run.host:
            print(f"Using local host runner '{settings.RB_HOST_RUNNER}' for knowledge generation.", file=sys.stderr)

    report = run.scan()
    await _run_concurrently(run.conventions(report), run.local_artifacts(report))
    if run.scan_only:
        status.stages.update(module_docs="skipped", git_insights="skipped", module_registry="skipped")
    else:
        slots = asyncio.Semaphore(api_limit)
        await _run_concurrently(run.module_docs(module_limit, slots), run.git_insights(slots))
    status.duration_seconds = round(time.monotonic() - started, 3)
    status.overall_status = _aggregate_states(list(status.stages.values()) + list(status.modules.values()))
    _write_refresh_status(root, status)
    return status


async def _refresh_pipeline_generation_entry(
    workspace: Path,
    *,
    full: bool = False,
) -> RefreshStatus:
    """Choose full, recovery, incremental, or no-op under the workspace lock."""
    from repobrain_engine.hub.incremental import (
        GROUPING_VERSION,
        _resume_failed_generation,
        ensure_clean_worktree,
        get_head_sha,
        incremental_refresh,
        initialize_full_generation_metadata,
    )
    from repobrain_engine.hub.refresh_lifecycle import (
        _protect_full_knowledge,
        find_recovery,
        generation_config,
        load_baseline,
        publish_candidate,
        save_recovery,
    )
    from repobrain_engine.hub.storage import (
        create_generation,
        new_generation_id,
        promote_generation,
        read_current_pointer,
        use_knowledge_root,
    )
    from repobrain_engine.hub.versions import select_refresh_baseline

    workspace = workspace.expanduser().resolve()
    ensure_clean_worktree(workspace)
    head_sha = get_head_sha(workspace)
    config = generation_config(grouping_version=GROUPING_VERSION)
    if config["scan_only"]:
        _protect_full_knowledge(workspace)
    active = read_current_pointer(workspace)

    selected = active if full else select_refresh_baseline(workspace, head_sha, config)
    baseline_generation = str(selected["generation"]) if selected else None
    recovery = None if full else find_recovery(
        workspace,
        target_head=head_sha,
        baseline_generation=baseline_generation,
        config=config,
    )
    if not full and recovery is None and active is not None and active["generation"] != baseline_generation:
        previous = find_recovery(
            workspace,
            target_head=head_sha,
            baseline_generation=str(active["generation"]),
            config=config,
        )
        if previous is not None and previous[1] == "full":
            recovery = previous
    if recovery is not None:
        generation_root, mode = recovery
        print(f"Continuing previous {mode} refresh / 继续上次更新", file=sys.stderr)
        if mode == "incremental":
            with committed_inputs(workspace, _committed_blob_hashes(workspace, head_sha)):
                return await _resume_failed_generation(workspace, generation_root=generation_root, model=None)
    else:
        if not full:
            pointer, snapshot = (
                load_baseline(workspace, config, pointer=selected)
                if selected is not None else (None, None)
            )
            if pointer is not None and snapshot is not None:
                if pointer["head_sha"] == head_sha:
                    ensure_clean_worktree(workspace)
                    if get_head_sha(workspace) != head_sha:
                        raise RuntimeError("HEAD changed while selecting knowledge; run `rb-refresh` again.")
                    if active is None or active["generation"] != pointer["generation"]:
                        promote_generation(
                            workspace,
                            generation=pointer["generation"],
                            head_sha=head_sha,
                            merkle_root=str(snapshot.get("merkle_root", "")),
                        )
                    print("Knowledge base is already up to date / 知识库已是最新", file=sys.stderr)
                    return RefreshStatus(
                        refresh_run_id=new_generation_id(head_sha),
                        overall_status="success",
                        head_sha=head_sha,
                        target_head=head_sha,
                        baseline_generation=baseline_generation,
                        mode="noop",
                    )
                if not config["scan_only"]:
                    print("Incremental refresh / 增量更新", file=sys.stderr)
                    return await incremental_refresh(workspace, config=config, baseline_pointer=pointer)
        print("Full rebuild / 全部重建" if full else "Building knowledge base / 构建完整知识库", file=sys.stderr)
        generation_root = create_generation(workspace, new_generation_id(head_sha), clone_active=False)
        save_recovery(
            generation_root,
            mode="full",
            target_head=head_sha,
            baseline_generation=baseline_generation,
            config=config,
        )

    # Keep all candidate progress on failure/interruption. Readers continue to
    # resolve the prior active generation until the entire candidate succeeds.
    with committed_inputs(workspace, _committed_blob_hashes(workspace, head_sha)), use_knowledge_root(generation_root):
        status = await _refresh_pipeline_into_generation(workspace, resume=recovery is not None)
        status.mode = "full"
        status.resumed = recovery is not None
        status.baseline_generation = baseline_generation
        status.target_head = head_sha
        _write_refresh_status(generation_root, status)
        if status.overall_status != "success":
            return status
        snapshot = initialize_full_generation_metadata(workspace, generation_root, head_sha, status)
        if status.overall_status == "success":
            publish_candidate(workspace, generation_root, snapshot, status, config)
    return status


async def refresh_pipeline(
    workspace: Path,
    *,
    full: bool = False,
) -> RefreshStatus:
    """Serialize and execute a generation-backed refresh."""
    from repobrain_engine.hub.storage import refresh_lock

    with refresh_lock(workspace):
        status = await _refresh_pipeline_generation_entry(workspace, full=full)
    metrics = f", tokens={status.token_usage.total_tokens:,}" if status.token_usage.total_tokens else ""
    print(
        f"Refresh status: {status.overall_status} "
        f"(exit code {status.exit_code}, {status.duration_seconds:.1f}s{metrics})",
        file=sys.stderr,
    )
    return status
