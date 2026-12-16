"""Refresh pipeline — scan the project and generate knowledge artifacts.

Orchestrates generation lifecycle, retry/concurrency, and stage execution.
State/resume tracking lives in :mod:`refresh_state` and deterministic artifact
builders live in :mod:`refresh_artifacts`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from repobrain_engine.hub._utils import redact_secrets
from repobrain_engine.hub.contracts import RefreshStatus
from repobrain_engine.hub.refresh_artifacts import (  # noqa: F401
    _build_fallback_conventions,
    _build_fallback_map_md,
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
)
from repobrain_engine.hub.storage import atomic_write_text, knowledge_root

logger = logging.getLogger(__name__)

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
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return rb_dir


def _get_retry_config(
    max_retries: int | None = None,
    base_delay: float | None = None,
) -> tuple[int, float]:
    """Read retry configuration from environment variables."""
    if max_retries is None:
        try:
            max_retries = max(0, int(os.environ.get("RB_REFRESH_RETRY_COUNT", "3")))
        except (ValueError, TypeError):
            max_retries = 3
    if base_delay is None:
        try:
            base_delay = max(0.0, float(os.environ.get("RB_REFRESH_RETRY_DELAY", "1.0")))
        except (ValueError, TypeError):
            base_delay = 1.0
    return max_retries, base_delay


def _is_retryable_error(exc: Exception) -> bool:
    """Check if an exception qualifies for retry during refresh.

    Delegates to the shared classifier in ``_providers`` with bare local
    ``asyncio.wait_for`` timeouts marked non-retryable so slow/stalling model
    attempts fail promptly instead of multiplying wall-clock latency.
    """
    from repobrain_engine.hub._providers import is_retryable_provider_error

    return is_retryable_provider_error(exc, retry_bare_timeout=False)


# Overhead allowed on top of one host-runner call when the outer per-group
# module budget is derived from it: process start, prompt assembly and parsing.
MODULE_TIMEOUT_OVERHEAD_SECONDS = 60.0

# Matches the RB_HOST_TIMEOUT_SECONDS default in config.py.
DEFAULT_HOST_TIMEOUT_SECONDS = 600.0


def module_agent_timeout() -> float:
    """Outer per-group budget for module agents, in seconds.

    An explicit RB_MODULE_AGENT_TIMEOUT_SECONDS always wins. Otherwise the
    budget is the host runner's own timeout plus a small overhead, so a group
    that legitimately uses the whole host call is not cut off by the outer
    limit (#138).
    """
    explicit = os.environ.get("RB_MODULE_AGENT_TIMEOUT_SECONDS", "").strip()
    if explicit:
        return float(explicit)
    raw_host = os.environ.get("RB_HOST_TIMEOUT_SECONDS", "").strip()
    try:
        host = float(raw_host) if raw_host else DEFAULT_HOST_TIMEOUT_SECONDS
    except ValueError:
        host = DEFAULT_HOST_TIMEOUT_SECONDS
    if host <= 0:
        host = DEFAULT_HOST_TIMEOUT_SECONDS
    return host + MODULE_TIMEOUT_OVERHEAD_SECONDS


async def _run_with_retry(
    coro_fn,
    *args,
    max_retries: int | None = None,
    base_delay: float | None = None,
    timeout: float | None = None,
    context: str = "",
    **kwargs,
):
    """Run an async coroutine with retry and exponential backoff."""
    max_retries, base_delay = _get_retry_config(max_retries, base_delay)
    for attempt in range(max_retries + 1):
        try:
            if timeout is not None and timeout > 0:
                return await asyncio.wait_for(coro_fn(*args, **kwargs), timeout=timeout)
            return await coro_fn(*args, **kwargs)
        except Exception as exc:
            if attempt >= max_retries or not _is_retryable_error(exc):
                raise
            delay = base_delay * (2 ** attempt)
            label = f" ({context})" if context else ""
            raw_msg = str(exc).replace("\n", " ").replace("\r", "")[:150]
            error_msg = raw_msg or type(exc).__name__
            print(
                f"  ⚠ Attempt {attempt + 1} failed{label}: {error_msg}. Retrying in {delay}s...",
                file=sys.stderr,
            )
            await asyncio.sleep(delay)


async def _run_concurrently(*coros) -> None:
    """Run coroutines concurrently, cancelling and awaiting siblings on any error."""
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _check_module_doc_paths(agents_dir: Path, groups_by_module: dict[str, list[str]]) -> None:
    """Reject duplicate document paths across the full set of module groups."""
    owners: dict[Path, tuple[str, str]] = {}
    for module, groups in groups_by_module.items():
        for group_name in groups:
            path = _agent_md_path(agents_dir, module, group_name, len(groups))
            if path in owners:
                other_module, other_group = owners[path]
                relative_path = path.relative_to(agents_dir.parent).as_posix()
                raise ValueError(
                    f"Module document path collision at {relative_path}: "
                    f"module {other_module!r} (group {other_group!r}) and "
                    f"module {module!r} (group {group_name!r})."
                )
            owners[path] = (module, group_name)


async def _refresh_pipeline_into_generation(
    workspace: Path,
    *,
    resume: bool = False,
) -> RefreshStatus:
    """Build a full generation, resuming only validated completed artifacts.

    Independent stages run concurrently:
    - ``conventions`` runs alongside local ``structure`` / ``knowledge_graph`` / ``indexes``.
    - ``module_docs`` runs alongside ``git_insights``.
    """
    from dataclasses import asdict
    from repobrain_engine.config import get_settings
    from repobrain_engine.hub.scanner import (
        ScanReport,
        build_knowledge_graph,
        extract_structure,
        full_scan,
        render_knowledge_graph_markdown,
        render_knowledge_graph_mermaid,
    )

    run_started = time.monotonic()
    settings = get_settings()
    scan_only_raw = os.environ.get("RB_REFRESH_SCAN_ONLY")
    refresh_scan_only = (
        bool(settings.RB_REFRESH_SCAN_ONLY) if scan_only_raw is None
        else scan_only_raw.strip().lower() in {"1", "true", "yes"}
    )
    rb_dir = _ensure_refresh_workspace_initialized(workspace)
    current_sha = _get_head_sha(workspace)
    previous_status = _load_previous_refresh_status(rb_dir) if resume else {}
    if previous_status.get("head_sha") != current_sha:
        previous_status = {}
    status = RefreshStatus(
        refresh_run_id=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"),
        overall_status="success",
        head_sha=current_sha,
        stages=previous_status.get("stages", {}),
        modules=previous_status.get("modules", {}),
        groups=previous_status.get("groups", {}),
        group_head_shas=previous_status.get("group_head_shas", {}),
        module_head_shas=previous_status.get("module_head_shas", {}),
    )
    status_lock = asyncio.Lock()

    def completed(stage: str, artifacts: tuple[str, ...], *, allow_empty: bool = False) -> bool:
        old_state = previous_status.get("stages", {}).get(stage)
        reusable_states = {"success", "skipped"} if refresh_scan_only else {"success"}
        if old_state not in reusable_states:
            return False
        if not all(_refresh_artifact_valid(rb_dir / name, allow_empty=allow_empty) for name in artifacts):
            return False
        status.stages[stage] = old_state
        if stage == "module_registry":
            status.warnings = list(previous_status.get("warnings", []))
        print(f"  → Continuing: preserved {stage}.", file=sys.stderr)
        _write_refresh_status(rb_dir, status)
        return True

    def finish(stage: str, state: str = "success", *, elapsed: float | None = None) -> None:
        status.stages[stage] = state
        if elapsed is not None:
            status.stage_durations_seconds[stage] = round(elapsed, 3)
        _write_refresh_status(rb_dir, status)

    async def finish_locked(stage: str, state: str = "success", *, elapsed: float | None = None) -> None:
        async with status_lock:
            finish(stage, state, elapsed=elapsed)

    model: "str | object | None" = None
    host_runner_mode = False
    if not refresh_scan_only:
        from agents import Runner, set_tracing_disabled
        from repobrain_engine.hub.agents import (
            build_refresh_agent,
            build_refresh_git_agent,
            build_refresh_module_swarm_v2,
            build_single_turn_convention_agent,
            create_model,
        )
        from repobrain_engine.hub.host_runner import is_host_runner_model
        from repobrain_engine.hub.scanner import detect_modules
        set_tracing_disabled(True)
        model = create_model(settings)
        host_runner_mode = is_host_runner_model(model)
        if host_runner_mode:
            print(f"Using local host runner '{settings.RB_HOST_RUNNER}' for knowledge generation.", file=sys.stderr)

    # Stage 1: Scan
    report = None
    if completed("scan", ("scan_report.json",)):
        try:
            payload = json.loads((rb_dir / "scan_report.json").read_text(encoding="utf-8"))
            payload["root"] = workspace
            defaults = asdict(ScanReport(root=workspace))
            if set(payload) != set(defaults):
                raise ValueError("incomplete saved scan")
            for name, value in payload.items():
                if name == "root":
                    continue
                expected = type(defaults[name])
                if expected is float:
                    valid = isinstance(value, (int, float)) and not isinstance(value, bool)
                else:
                    valid = type(value) is expected
                if not valid:
                    raise ValueError(f"invalid saved scan field: {name}")
            report = ScanReport(**payload)
        except (OSError, ValueError, TypeError):
            status.stages.pop("scan", None)
    if report is None:
        t0 = time.monotonic()
        print("[1/8] Scanning project...", file=sys.stderr)
        report = full_scan(workspace)
        scan_payload = asdict(report)
        scan_payload["root"] = str(report.root)
        atomic_write_text(rb_dir / "scan_report.json", json.dumps(scan_payload, ensure_ascii=False, indent=2))
        finish("scan", elapsed=time.monotonic() - t0)

    # Stages 2-5: Run LLM conventions concurrently with local structure/graph/indexes.
    need_conventions = not completed("conventions", ("conventions.md",))
    need_structure = not completed("structure", ("structure.md",))
    graph_artifacts = (
        "knowledge_graph.json",
        "knowledge_graph.md",
        "knowledge_graph.mmd",
        "graph/nodes.jsonl",
        "graph/edges.jsonl",
    )
    need_graph = not completed("knowledge_graph", graph_artifacts, allow_empty=True)
    need_indexes = not completed("indexes", ("document_index.md", "data_overview.md", "media_manifest.md"))

    async def _run_conventions_stage() -> None:
        if not need_conventions:
            return
        t0 = time.monotonic()
        print("[2/8] Analyzing project conventions...", file=sys.stderr)
        if refresh_scan_only:
            atomic_write_text(rb_dir / "conventions.md", _build_fallback_conventions(report))
            await finish_locked("conventions", "skipped", elapsed=time.monotonic() - t0)
            return
        agent = (
            build_single_turn_convention_agent(model)
            if host_runner_mode
            else build_refresh_agent(model or "")
        )
        try:
            result = await _run_with_retry(
                Runner.run,
                agent,
                _format_scan_report(report),
                timeout=float(os.environ.get("RB_REFRESH_AGENT_TIMEOUT_SECONDS", "300")),
                context="Conventions swarm",
            )
            content = str(result.final_output).strip()
            if not content:
                raise ValueError("empty conventions output")
        except Exception as exc:
            async with status_lock:
                status.stage_durations_seconds["conventions"] = round(time.monotonic() - t0, 3)
                _mark_stage_failure(status, "conventions", str(exc) or type(exc).__name__, partial=False)
                _write_refresh_status(rb_dir, status)
        else:
            atomic_write_text(rb_dir / "conventions.md", content)
            async with status_lock:
                _record_stage_usage(status, "conventions", result)
                finish("conventions", "success", elapsed=time.monotonic() - t0)

    async def _run_local_scan_artifacts() -> None:
        if need_structure:
            t0 = time.monotonic()
            print("[3/8] Generating structure.md...", file=sys.stderr)
            structure_md = await asyncio.to_thread(extract_structure, workspace)
            atomic_write_text(rb_dir / "structure.md", structure_md)
            await finish_locked("structure", elapsed=time.monotonic() - t0)
        if need_graph:
            t0 = time.monotonic()
            print("[4/8] Building knowledge graph artifacts...", file=sys.stderr)
            graph = await asyncio.to_thread(build_knowledge_graph, workspace, report)
            atomic_write_text(rb_dir / "knowledge_graph.json", json.dumps(graph, ensure_ascii=False, indent=2))
            _export_normalized_graph_store(rb_dir, graph)
            atomic_write_text(rb_dir / "knowledge_graph.md", render_knowledge_graph_markdown(graph))
            atomic_write_text(rb_dir / "knowledge_graph.mmd", render_knowledge_graph_mermaid(graph))
            await finish_locked("knowledge_graph", elapsed=time.monotonic() - t0)
        if need_indexes:
            t0 = time.monotonic()
            print("[5/8] Writing document/data/media indexes...", file=sys.stderr)
            for name, content in zip(
                ("document_index.md", "data_overview.md", "media_manifest.md"),
                _build_non_code_indexes(report),
            ):
                atomic_write_text(rb_dir / name, content)
            await finish_locked("indexes", elapsed=time.monotonic() - t0)

    await _run_concurrently(_run_conventions_stage(), _run_local_scan_artifacts())

    if refresh_scan_only:
        finish("module_docs", "skipped")
        finish("git_insights", "skipped")
        finish("module_registry", "skipped")
    else:
        module_timeout = module_agent_timeout()
        need_git_insights = not completed("git_insights", ("modules/_git_insights.md",))

        async def _run_module_docs_stage() -> None:
            t0 = time.monotonic()
            print("[6/8] Module agents learning codebase...", file=sys.stderr)
            entries = build_refresh_module_swarm_v2(model, workspace)
            expected_groups = {module: [name for name, _, _ in groups] for module, groups in entries}
            agents_dir = rb_dir / "agents"
            async with status_lock:
                try:
                    _check_module_doc_paths(agents_dir, expected_groups)
                except ValueError as exc:
                    _mark_stage_failure(status, "module_docs", redact_secrets(exc), partial=False)
                    finish("module_docs", "failed", elapsed=time.monotonic() - t0)
                    return
                module_entries = _filter_completed_groups_for_head(
                    module_entries=entries,
                    previous_status=previous_status,
                    current_sha=current_sha,
                    refresh_status=status,
                    agents_dir=agents_dir,
                )
                _write_refresh_status(rb_dir, status)
            module_sem = asyncio.Semaphore(max(1, int(os.environ.get("RB_REFRESH_CONCURRENCY", "8"))))
            api_sem = asyncio.Semaphore(max(1, int(os.environ.get("RB_API_CONCURRENCY", "5"))))

            async def run_module(entry: tuple) -> None:
                async with module_sem:
                    module, groups = entry

                    async def run_group(group_name: str, group, agent) -> None:
                        del group
                        state, reason, content, run_result = "success", None, None, None
                        try:
                            async with api_sem:
                                run_result = await _run_with_retry(
                                    Runner.run,
                                    agent,
                                    "Analyze the pre-loaded source code and produce a comprehensive Markdown knowledge document.",
                                    max_turns=3,
                                    timeout=module_timeout,
                                    context=f"{module}/{group_name}",
                                )
                            content = str(run_result.final_output).strip()
                            if not content:
                                state, reason = "failed", "empty output"
                        except Exception as exc:
                            state, reason = "failed", str(exc) or type(exc).__name__
                            content = None
                        async with status_lock:
                            if run_result is not None:
                                _record_stage_usage(status, "module_docs", run_result)
                            if content:
                                path = _agent_md_path(agents_dir, module, group_name, len(expected_groups[module]))
                                try:
                                    atomic_write_text(path, content)
                                except OSError as exc:
                                    state, reason = "failed", f"knowledge document could not be saved: {exc}"
                            # Persisting success only after the artifact removes the
                            # old crash window between status and Markdown writes.
                            _mark_group_completion(
                                status,
                                module=module,
                                group_name=group_name,
                                state=state,
                                head_sha=current_sha,
                            )
                            if reason:
                                _mark_module_failure(status, module, group_name, reason, state)
                            _write_refresh_status(rb_dir, status)

                    results = await asyncio.gather(*(run_group(*group) for group in groups), return_exceptions=True)
                    for result in results:
                        if isinstance(result, BaseException):
                            raise result
                    async with status_lock:
                        status.modules[module] = _aggregate_states([
                            status.groups[_group_key(module, name)]
                            for name in expected_groups[module]
                        ])
                        if current_sha:
                            status.module_head_shas[module] = current_sha
                        _write_refresh_status(rb_dir, status)

            results = await asyncio.gather(*(run_module(entry) for entry in module_entries), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            async with status_lock:
                for module in detect_modules(workspace):
                    if module not in status.modules:
                        _mark_module_failure(status, module, None, "module produced no group agents", "failed")
                finish(
                    "module_docs",
                    _aggregate_states(list(status.modules.values()), skipped_state="skipped"),
                    elapsed=time.monotonic() - t0,
                )

        async def _run_git_insights_stage() -> None:
            if not need_git_insights:
                return
            t0 = time.monotonic()
            print("[7/8] Analyzing git history...", file=sys.stderr)
            try:
                run_result = None
                if host_runner_mode:
                    await asyncio.to_thread(_write_host_runner_git_insights, workspace)
                else:
                    run_result = await _run_with_retry(
                        Runner.run,
                        build_refresh_git_agent(model, workspace),
                        "Analyze the project's git history and write your git insights document.",
                        max_turns=25,
                        timeout=module_timeout,
                        context="Git agent",
                    )
                if not _refresh_artifact_valid(rb_dir / "modules/_git_insights.md"):
                    raise ValueError("git insights agent did not save its knowledge document")
                async with status_lock:
                    if run_result is not None:
                        _record_stage_usage(status, "git_insights", run_result)
                    finish("git_insights", elapsed=time.monotonic() - t0)
            except Exception as exc:
                async with status_lock:
                    status.stage_durations_seconds["git_insights"] = round(time.monotonic() - t0, 3)
                    _mark_stage_failure(status, "git_insights", str(exc) or type(exc).__name__, partial=False)
                    _write_refresh_status(rb_dir, status)

        # Stages 6 & 7 are independent and run concurrently.
        await _run_concurrently(_run_module_docs_stage(), _run_git_insights_stage())

        if settings.RB_MODULE_DOC_TARGET_CHARS:
            # Finalization renders the published map from each document's
            # first line. Avoid generating a second map that it would discard.
            finish("module_registry", "skipped")
        elif not completed("module_registry", ("map.md", "module_registry.json", "module_registry.md")):
            t0 = time.monotonic()
            print("[8/8] Generating module map...", file=sys.stderr)
            try:
                try:
                    content = await _generate_map_md(workspace, model or "")
                    if not content.strip():
                        raise ValueError("empty map output")
                except Exception as exc:
                    agent_error = f"Map Agent failed: {exc}"
                    try:
                        content = _build_fallback_map_md(workspace)
                    except Exception as fallback_exc:
                        raise RuntimeError(
                            f"{agent_error}; deterministic map fallback failed: {fallback_exc}"
                        ) from fallback_exc
                    status.warnings.extend([agent_error, "Deterministic map fallback used."])
                atomic_write_text(rb_dir / "map.md", content)
                registry_entries = _build_module_registry_entries(workspace, status)
                atomic_write_text(
                    rb_dir / "module_registry.json",
                    json.dumps(
                        [entry.model_dump(mode="json") for entry in registry_entries],
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
                atomic_write_text(rb_dir / "module_registry.md", _render_module_registry_markdown(registry_entries))
                finish("module_registry", elapsed=time.monotonic() - t0)
            except Exception as exc:
                status.stage_durations_seconds["module_registry"] = round(time.monotonic() - t0, 3)
                _mark_stage_failure(status, "module_registry", str(exc), partial=False)
                _write_refresh_status(rb_dir, status)

    if current_sha:
        atomic_write_text(rb_dir / ".last_refresh_sha", current_sha)
    status.duration_seconds = round(time.monotonic() - run_started, 3)
    status.overall_status = _aggregate_states(list(status.stages.values()) + list(status.modules.values()))
    _write_refresh_status(rb_dir, status)
    usage_note = (
        f", tokens={status.token_usage.total_tokens:,}"
        if status.token_usage.total_tokens > 0 else ""
    )
    print(
        f"Refresh status: {status.overall_status} (exit code {status.exit_code}, {status.duration_seconds:.1f}s{usage_note})",
        file=sys.stderr,
    )
    return status


async def _refresh_pipeline_generation_entry(
    workspace: Path,
    *,
    full: bool = False,
) -> RefreshStatus:
    """Choose full, recovery, incremental, or no-op under the workspace lock."""
    from repobrain_engine.hub.incremental import (
        _resume_failed_generation,
        ensure_clean_worktree,
        get_head_sha,
        incremental_refresh,
        initialize_full_generation_metadata,
    )
    from repobrain_engine.hub.refresh_lifecycle import (
        ensure_publishable,
        find_recovery,
        generation_config,
        load_baseline,
        save_recovery,
    )
    from repobrain_engine.hub.storage import (
        atomic_write_json,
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
    config = generation_config()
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
    with use_knowledge_root(generation_root):
        status = await _refresh_pipeline_into_generation(workspace, resume=recovery is not None)
        status.mode = "full"
        status.resumed = recovery is not None
        status.baseline_generation = baseline_generation
        status.target_head = head_sha
        atomic_write_json(generation_root / "status.json", status.model_dump(mode="json"))
        if status.overall_status != "success":
            return status
        snapshot = initialize_full_generation_metadata(workspace, generation_root, head_sha, status)
        atomic_write_json(generation_root / "refresh_config.json", config)
    ensure_publishable(workspace, generation_root, head_sha)
    promote_generation(
        workspace,
        generation=generation_root.name,
        head_sha=head_sha,
        merkle_root=str(snapshot.get("merkle_root", "")),
    )
    (generation_root / "resume.json").unlink(missing_ok=True)
    return status


async def refresh_pipeline(
    workspace: Path,
    *,
    full: bool = False,
) -> RefreshStatus:
    """Serialize and execute a generation-backed refresh."""
    from repobrain_engine.hub.storage import refresh_lock

    with refresh_lock(workspace):
        return await _refresh_pipeline_generation_entry(
            workspace,
            full=full,
        )


async def _generate_map_md(workspace: Path, model: str) -> str:
    """Generate map.md by feeding agent.md files to a Map Agent."""
    from repobrain_engine.hub.agents import build_map_agent

    try:
        from agents import Runner
    except ImportError:
        raise ImportError(
            "OpenAI Agent SDK not found. Install: pip install repobrain-engine"
        ) from None

    agents_dir = knowledge_root(workspace) / "agents"
    if not agents_dir.exists():
        return _build_fallback_map_md(workspace)

    agent_docs: list[tuple[str, str]] = []
    for item in sorted(agents_dir.iterdir()):
        if item.is_file() and item.suffix == ".md":
            module_name = item.stem
            try:
                content = item.read_text(encoding="utf-8")
                agent_docs.append((module_name, content))
            except OSError:
                continue
        elif item.is_dir():
            module_name = item.name
            for md_file in sorted(item.glob("*.md")):
                try:
                    content = md_file.read_text(encoding="utf-8")
                    agent_docs.append((f"{module_name}/{md_file.stem}", content))
                except OSError:
                    continue

    if not agent_docs:
        return _build_fallback_map_md(workspace)

    max_batch_chars = int(os.environ.get("RB_MAP_BATCH_CHARS", "30000"))
    max_doc_chars = 20_000

    batches: list[list[str]] = []
    current_batch: list[str] = []
    current_chars = 0

    for name, content in agent_docs:
        header = f"\n---\n## Agent: {name}\n"
        truncated = content[:max_doc_chars] if len(content) > max_doc_chars else content
        part = header + truncated
        if current_batch and current_chars + len(part) > max_batch_chars:
            batches.append(current_batch)
            current_batch = []
            current_chars = 0
        current_batch.append(part)
        current_chars += len(part)

    if current_batch:
        batches.append(current_batch)

    map_agent = build_map_agent(model)
    map_timeout = float(os.environ.get("RB_MAP_AGENT_TIMEOUT_SECONDS", "300"))
    map_sem = asyncio.Semaphore(max(1, int(os.environ.get("RB_API_CONCURRENCY", "5"))))

    async def _run_map_batch(batch: list[str], batch_idx: int) -> str:
        prompt = "Create a map.md from these module knowledge documents:\n" + "\n".join(batch)
        async with map_sem:
            result = await _run_with_retry(
                Runner.run,
                map_agent,
                prompt,
                timeout=map_timeout,
                context=f"Map agent batch {batch_idx}",
            )
        return str(result.final_output).strip()

    if len(batches) == 1:
        return await _run_map_batch(batches[0], 0)

    print(
        f"  → Map Agent: {len(agent_docs)} docs split into {len(batches)} batches",
        file=sys.stderr,
    )
    partial_maps = await asyncio.gather(
        *[_run_map_batch(batch, i) for i, batch in enumerate(batches)]
    )
    combined_parts: list[str] = []
    for i, partial in enumerate(partial_maps):
        if i == 0:
            combined_parts.append(partial)
        else:
            lines = partial.splitlines()
            start = 0
            for j, line in enumerate(lines):
                if line.strip().startswith("## "):
                    start = j
                    break
            combined_parts.append("\n".join(lines[start:]))

    return "\n\n".join(combined_parts)
