"""Committed-diff, Agent-group incremental refresh.

Git establishes what changed.  RepoBrain builds a bounded group candidate graph
and two independent, tool-free agents decide which groups are actually affected.
Only an approved plan is executed and promoted as a new storage generation.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from repobrain_engine.hub._constants import SOURCE_CODE_EXTS
from repobrain_engine.hub.contracts import (
    ChangeRecord,
    FailureRecord,
    ImpactCandidate,
    ImpactDecision,
    ImpactPlan,
    ImpactVerification,
    RefreshStatus,
)
from repobrain_engine.hub.generation_snapshot import (
    GROUPING_VERSION,
    SNAPSHOT_SCHEMA_VERSION,
    DirtyWorktreeError,
    IncrementalRefreshError,
    _artifact_path,
    _committed_blob_hashes,
    _content_hash,
    _group_inventory,
    _load_snapshot_from_root,
    _run_git,
    ensure_clean_worktree,
    get_head_sha,
    load_active_snapshot,
    save_snapshot,
)
from repobrain_engine.hub.impact import (
    build_impact_plan,
    build_initial_candidates,
    run_impact_planner,
    run_impact_verifier,
    track_impact_usage,
)
from repobrain_engine.hub.incremental_artifacts import (
    _remove_orphan_agent_docs,
    execute_affected_groups,
    render_incremental_map,
    update_related_artifacts,
)
from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    create_generation,
    new_generation_id,
    read_current_pointer,
    use_knowledge_root,
    write_run_record,
)

from ._git_blobs import BATCH_BYTES, BATCH_FILES, git_blobs
from ._semantic_cache import WorkspaceSnapshot, current_cache, semantic_scope
from ._utils import is_source_text, redact_secrets
from .refresh_execution import group_concurrency
from .refresh_lifecycle import (
    generation_config,
    load_incremental_recovery,
    publish_candidate,
    read_json_object,
    save_recovery,
)
from .refresh_state import _write_refresh_status, failure_reason, refresh_stage

__all__ = [
    "GROUPING_VERSION",
    "SNAPSHOT_SCHEMA_VERSION",
    "ChangeRecord",
    "DirtyWorktreeError",
    "ImpactCandidate",
    "ImpactDecision",
    "ImpactPlan",
    "ImpactVerification",
    "IncrementalRefreshError",
    "MissingBaselineError",
    "RefreshStatus",
    "_artifact_path",
    "_remove_orphan_agent_docs",
    "build_change_set",
    "build_initial_candidates",
    "build_workspace_snapshot",
    "ensure_clean_worktree",
    "get_head_sha",
    "incremental_refresh",
    "initialize_full_generation_metadata",
    "load_active_snapshot",
    "run_impact_planner",
    "run_impact_verifier",
    "save_snapshot",
]


class MissingBaselineError(IncrementalRefreshError):
    """Raised when incremental refresh has no generation snapshot to compare."""


def build_workspace_snapshot(
    workspace: Path,
    head_sha: str,
    *,
    previous: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build the committed-source snapshot used by later incremental refreshes."""
    # Use committed blob identity for reuse, then verify the actual checkout
    # content before accepting any cached adapter result.
    file_hashes = _committed_blob_hashes(workspace, head_sha)
    active = current_cache.get()
    scope = nullcontext(active) if active and active.root == workspace else semantic_scope(workspace)
    with scope as cache:
        if (isinstance(previous, WorkspaceSnapshot)
                and previous.get("schema_version") == SNAPSHOT_SCHEMA_VERSION
                and previous.get("grouping_version") == GROUPING_VERSION):
            previous.reuse(cache, file_hashes)
        snapshot = WorkspaceSnapshot(_snapshot_data(workspace, head_sha, previous, file_hashes))
        snapshot.files = {path: record for path, record in cache.files.items() if path in file_hashes}
        return snapshot


def _snapshot_data(
    workspace: Path, head_sha: str, previous: Mapping[str, object] | None, file_hashes: dict[str, str],
) -> dict[str, object]:
    from .context_index import build_context_index

    inventory = _group_inventory(workspace, previous)
    groups = dict(inventory["groups"])
    # Group hashes retain SHA-256 source hashes for Agent cache identity.
    group_hashes: dict[str, str] = {}
    for group_id, group in inventory["_group_objects"].items():
        hashed_lines: list[str] = []
        for source in group.files:
            rel_path = source.rel_path
            content = source.content
            if rel_path.startswith("[summary] "):
                # A shared source may be summarized into several groups. Its
                # original bytes also anchor the inherited facts of those groups.
                path = workspace / rel_path.removeprefix("[summary] ")
                content = path.read_bytes().decode("utf-8")
            hashed_lines.append(f"{rel_path}\0{_content_hash(content)}")
        group_hashes[group_id] = _content_hash("\n".join(sorted(hashed_lines)))
    merkle_root = _content_hash(
        "\n".join(f"{path}\0{digest}" for path, digest in sorted(file_hashes.items()))
    )
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "grouping_version": GROUPING_VERSION,
        "head_sha": head_sha,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "merkle_root": merkle_root,
        "file_hashes": file_hashes,
        "context_index": build_context_index(workspace, file_hashes, previous),
        "group_hashes": group_hashes,
        "groups": groups,
        "file_to_group": inventory["file_to_group"],
        "dependencies": inventory["dependencies"],
        "reverse_dependencies": inventory["reverse_dependencies"],
        "edge_reasons": inventory["edge_reasons"],
        "edge_types": inventory["edge_types"],
        "token_to_groups": inventory["token_to_groups"],
    }


def _semantic_summary(workspace: Path, rel_path: str, content: str | None) -> tuple[list[str], str, list[str]]:
    if content is None or Path(rel_path).suffix.lower() not in SOURCE_CODE_EXTS:
        return [], "", []
    from repobrain_engine.hub.semantic_index import analyze_source_file

    semantics = analyze_source_file(
        workspace,
        workspace / rel_path,
        rel_path=rel_path,
        content=content,
    )
    symbols = sorted(f"{symbol.kind}:{symbol.name}" for symbol in semantics.symbols)
    return symbols, semantics.signature_summary, sorted(set(semantics.imports))


def _semantic_noop_hint(old: str | None, new: str | None, old_sig: str, new_sig: str) -> bool:
    if old is None or new is None or old_sig != new_sig:
        return False

    def normalized(content: str) -> str:
        lines: list[str] = []
        for line in content.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "//", "/*", "*", "*/")):
                continue
            lines.append(re.sub(r"\s+", "", stripped))
        return "".join(lines)

    return normalized(old) == normalized(new)


@dataclass(frozen=True)
class _Change:
    kind: str
    old_path: str | None
    path: str
    before: str | None
    after: str | None


def _diff_entries(workspace: Path, baseline: str, target: str) -> list[_Change]:
    # Use full object IDs, so even names containing newlines never enter the
    # line-oriented cat-file protocol. A gitlink names a commit, not a blob.
    result = _run_git(
        workspace,
        ["diff", "--raw", "--no-abbrev", "-z", "-M", baseline, target,
         "--", ".", ":(exclude).repobrain", ":(exclude).repobrain/**"],
        text=False, timeout=15,
    )
    if result.returncode:
        detail = os.fsdecode(result.stderr or b"").strip()
        raise IncrementalRefreshError(redact_secrets(detail) or "Unable to compare baseline commit to HEAD.")
    fields = iter(os.fsdecode(part) for part in result.stdout.split(b"\0") if part)
    entries = []
    try:
        for metadata in fields:
            old_mode, new_mode, before, after, status = metadata.removeprefix(":").split()
            code = status[0]
            old_path = next(fields) if code in {"R", "C"} else None
            path = next(fields)
            kind = "renamed" if old_path else {"A": "added", "D": "deleted"}.get(code, "modified")
            entries.append(_Change(
                kind, old_path, path,
                None if old_mode in {"000000", "160000"} else before,
                None if new_mode in {"000000", "160000"} else after,
            ))
    except (StopIteration, ValueError) as exc:
        raise IncrementalRefreshError("Malformed path record from git diff.") from exc
    return entries


def _patches(workspace: Path, baseline: str, target: str, entries: list[_Change]) -> dict[_Change, str]:
    if not entries:
        return {}
    # Rename pairs are diffed alone. Other entries are already classified, so
    # Git must not pair an unrelated deletion and addition within a sub-batch.
    paths = [f":(literal){p}" for entry in entries for p in (entry.old_path, entry.path) if p]
    options = ["-M"] if len(entries) == 1 else ["--no-renames", "--numstat", "-z", "-p"]
    result = _run_git(
        workspace,
        ["diff", "--no-ext-diff", "--unified=3", *options, baseline, target, "--", *paths],
        text=False, timeout=15,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise IncrementalRefreshError(redact_secrets(detail) or "Unable to read Git diff.")
    parts = [result.stdout]
    if len(entries) > 1:
        # Verify patch order using raw names, never quoted diff headers. Split
        # before universal-newline translation: a CR inside a hunk is data.
        stats, _, data = result.stdout.partition(b"\0\0")
        names = [os.fsdecode(row.split(b"\t", 2)[-1]) for row in stats.split(b"\0")]
        parts = re.split(rb"(?<=\n)(?=diff --git )", data)
        if names != [entry.path for entry in entries] or len(parts) != len(entries):
            # A type change can emit two patches and textconv can suppress one.
            return {entry: _patches(workspace, baseline, target, [entry])[entry] for entry in entries}
    return {
        entry: part.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        for entry, part in zip(entries, parts, strict=True)
    }


def _object_ids(entries: list[_Change]) -> list[str]:
    return list(dict.fromkeys(oid for entry in entries for oid in (entry.before, entry.after) if oid))


def _change_batches(workspace: Path, entries: list[_Change]) -> Iterator[list[_Change]]:
    for start in range(0, len(entries), BATCH_FILES):
        window = entries[start:start + BATCH_FILES]
        sizes = git_blobs(workspace, _object_ids(window), sizes=True)
        batch = []
        total = path_bytes = 0
        for entry in window:
            size = sum(sizes[oid] for oid in (entry.before, entry.after) if oid)
            width = len(os.fsencode(entry.path)) + 12
            # Also bound the literal pathspecs for Windows command lines.
            if batch and (total + size > BATCH_BYTES or path_bytes + width > 16000):
                yield batch
                batch = []
                total = path_bytes = 0
            batch.append(entry)
            total += size
            path_bytes += width
        if batch:
            yield batch


def _changed_sources(
    workspace: Path, baseline: str, target: str,
) -> Iterator[tuple[_Change, str | None, str | None, str]]:
    def source(oid: str | None) -> str | None:
        if oid is None:
            return None
        data = blobs[oid]
        return data.decode("utf-8") if is_source_text((data,)) else None

    try:
        entries = _diff_entries(workspace, baseline, target)
        # A file replaced by a directory selects that subtree in a literal diff.
        parents = {p.as_posix() for entry in entries for name in (entry.old_path, entry.path)
                   if name for p in Path(name).parents}
        for batch in _change_batches(workspace, entries):
            blobs = git_blobs(workspace, _object_ids(batch))
            ordinary = [entry for entry in batch if not entry.old_path and entry.path not in parents]
            patches = _patches(workspace, baseline, target, ordinary)
            for entry in batch:
                if entry not in patches:
                    patches.update(_patches(workspace, baseline, target, [entry]))
                yield entry, source(entry.before), source(entry.after), patches[entry]
    except subprocess.TimeoutExpired as exc:
        raise IncrementalRefreshError("git diff timed out while reading changes.") from exc
    except ValueError as exc:
        raise IncrementalRefreshError(str(exc)) from exc


def build_change_set(workspace: Path, baseline_head: str, target_head: str) -> list[ChangeRecord]:
    """Build rename-aware, semantic change records for two committed trees."""
    changes: list[ChangeRecord] = []
    for entry, old_content, new_content, patch in _changed_sources(workspace, baseline_head, target_head):
        change_type, old_path, path = entry.kind, entry.old_path, entry.path
        old_symbols, old_sig, old_imports = _semantic_summary(workspace, old_path or path, old_content)
        new_symbols, new_sig, new_imports = _semantic_summary(workspace, path, new_content)
        patch = redact_secrets(patch)[:20_000]
        changes.append(
            ChangeRecord(
                path=path,
                old_path=old_path,
                change_type=change_type,
                patch=patch,
                old_symbols=old_symbols,
                new_symbols=new_symbols,
                signature_changed=old_sig != new_sig,
                imports_added=sorted(set(new_imports) - set(old_imports)),
                imports_removed=sorted(set(old_imports) - set(new_imports)),
                semantic_noop_hint=_semantic_noop_hint(old_content, new_content, old_sig, new_sig),
            )
        )
    return changes


def _status_for_unresolved(
    *,
    run_id: str,
    head_sha: str,
    reason: str,
    baseline_generation: str | None = None,
) -> RefreshStatus:
    status = RefreshStatus(
        refresh_run_id=run_id,
        overall_status="unresolved",
        head_sha=head_sha,
        target_head=head_sha,
        baseline_generation=baseline_generation,
        mode="incremental",
    )
    status.stages["impact_plan"] = "unresolved"
    status.failures.append(FailureRecord(stage="impact_plan", reason=reason))
    return status


def _write_registry(workspace: Path, root: Path, status: RefreshStatus) -> None:
    from .refresh_artifacts import (
        _build_module_registry_entries,
        _render_module_registry_markdown,
    )

    entries = _build_module_registry_entries(workspace, status)
    atomic_write_json(root / "module_registry.json", [entry.model_dump(mode="json") for entry in entries])
    atomic_write_text(root / "module_registry.md", _render_module_registry_markdown(entries))


async def _execute_incremental(
    workspace: Path, root: Path, snapshot: dict, plan: ImpactPlan, model: object,
    status: RefreshStatus, config: dict[str, object],
) -> RefreshStatus:
    """Execute one plan on a new or resumed staging generation."""
    started = time.monotonic()
    status.stages.update(diff="success", impact_plan="success")
    status.overall_status = "partial"
    with use_knowledge_root(root):
        _write_refresh_status(root, status)
        with refresh_stage(
            root, status, "module_docs",
            success="success" if plan.affected_group_ids else "skipped",
        ):
            plan.validate_decisions()
            await execute_affected_groups(workspace, snapshot, plan.affected_group_ids, model, status)
            for key in plan.affected_group_ids:
                expected = "success" if key in snapshot["groups"] else "skipped"
                if status.groups.get(key) != expected:
                    raise IncrementalRefreshError(f"Missing successful completion of group {key}.")
            for group in snapshot["groups"].values():
                # Unaffected groups retain their verified artifacts.
                status.modules[group["module"]] = "success"

        with refresh_stage(
            root, status, "artifacts",
            success="success" if plan.artifacts else "skipped",
        ):
            update_related_artifacts(workspace, snapshot, plan.changes, plan.artifacts)
            if {"agent_docs", "map"}.intersection(plan.artifacts):
                _write_registry(workspace, root, status)

        status.overall_status = "success"
        status.duration_seconds = round(status.duration_seconds + time.monotonic() - started, 3)
        publish_candidate(workspace, root, snapshot, status, config)
    return status


async def _resume_failed_generation(
    workspace: Path,
    *,
    generation_root: Path,
    model: object | None,
) -> RefreshStatus:
    """Reuse only valid checkpoints from the matching incremental task."""
    group_concurrency()
    recovery = read_json_object(generation_root / "resume.json")
    if recovery is None:
        raise IncrementalRefreshError("Missing incremental recovery journal.")
    try:
        plan, snapshot = load_incremental_recovery(generation_root, recovery)
    except (OSError, ValueError, TypeError) as exc:
        raise IncrementalRefreshError("Inconsistent incremental recovery. Replan the refresh.") from exc
    if model is None:
        from repobrain_engine.config import get_settings

        from .agents import create_model

        model = create_model(get_settings())

    status = RefreshStatus(
        refresh_run_id=plan.run_id,
        overall_status="partial",
        head_sha=plan.target_head,
        target_head=plan.target_head,
        baseline_generation=plan.baseline_generation,
        impact_round=plan.round,
        affected_groups=plan.affected_group_ids,
        unaffected_groups=plan.unaffected_group_ids,
        impact_plan_path=str(generation_root / "impact_plan.json"),
        mode="incremental",
        resumed=True,
    )
    return await _execute_incremental(
        workspace, generation_root, snapshot, plan, model, status, recovery["config"],
    )


async def incremental_refresh(
    workspace: Path,
    *,
    model: object | None = None,
    config: dict[str, object] | None = None,
    baseline_pointer: dict[str, object] | None = None,
) -> RefreshStatus:
    """Run the committed-diff impact loop and atomically promote on success."""
    workspace = workspace.expanduser().resolve()
    ensure_clean_worktree(workspace)
    target_head = get_head_sha(workspace)
    from ._utils import committed_inputs

    with committed_inputs(workspace, _committed_blob_hashes(workspace, target_head)):
        return await _refresh_at_commit(workspace, target_head, model, config, baseline_pointer)


async def _refresh_at_commit(
    workspace: Path,
    target_head: str,
    model: object | None,
    config: dict[str, object] | None,
    baseline_pointer: dict[str, object] | None,
) -> RefreshStatus:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    pointer = baseline_pointer if baseline_pointer is not None else read_current_pointer(workspace)
    if pointer is not None:
        name = str(pointer.get("generation", ""))
        if name in {"", ".", ".."} or Path(name).name != name:
            raise IncrementalRefreshError("Invalid baseline generation id.")
    baseline = (
        _load_snapshot_from_root(workspace / ".repobrain" / "generations" / str(pointer["generation"]))
        if pointer is not None else None
    )
    if pointer is None or baseline is None or baseline.get("grouping_version") != GROUPING_VERSION:
        status = _status_for_unresolved(
            run_id=run_id,
            head_sha=target_head,
            reason="No compatible generation baseline exists. Run `rb-refresh` to build it.",
        )
        status.impact_plan_path = str(
            write_run_record(workspace, run_id, status.model_dump(mode="json"))
        )
        return status

    baseline_head = str(baseline.get("head_sha", ""))
    baseline_generation = str(pointer.get("generation", ""))
    if baseline_head == target_head:
        return RefreshStatus(
            refresh_run_id=run_id,
            overall_status="success",
            head_sha=target_head,
            target_head=target_head,
            baseline_generation=baseline_generation,
            mode="noop",
            stages={"diff": "skipped", "impact_plan": "skipped", "module_docs": "skipped"},
        )

    from .group_facts import facts_enabled, include_changed_inputs

    group_concurrency()
    started = time.monotonic()
    changes = build_change_set(workspace, baseline_head, target_head)
    target = build_workspace_snapshot(workspace, target_head, previous=baseline)
    if model is None:
        from repobrain_engine.config import get_settings

        from .agents import create_model

        model = create_model(get_settings())
    status = RefreshStatus(
        refresh_run_id=run_id, overall_status="partial", head_sha=target_head,
        target_head=target_head, baseline_generation=baseline_generation, mode="incremental",
    )
    try:
        with track_impact_usage(status):
            plan = await build_impact_plan(
                run_id=run_id,
                baseline_generation=baseline_generation,
                baseline=baseline,
                target=target,
                changes=changes,
                model=model,
                max_rounds=max(1, int(os.environ.get("RB_IMPACT_MAX_ROUNDS", "3"))),
            )
        if not plan.unresolved_group_ids and facts_enabled():
            include_changed_inputs(
                plan, baseline, target, workspace / ".repobrain" / "generations" / baseline_generation,
            )
    except (Exception, asyncio.CancelledError) as exc:
        status.overall_status = "failed"
        status.stages["impact_plan"] = "failed"
        status.failures.append(FailureRecord(stage="impact_plan", reason=failure_reason(exc)))
        write_run_record(workspace, run_id, status.model_dump(mode="json"))
        raise

    status.duration_seconds = round(time.monotonic() - started, 3)
    status.stage_durations_seconds["impact_plan"] = status.duration_seconds
    status.impact_round = plan.round
    status.affected_groups = plan.affected_group_ids
    status.unaffected_groups = plan.unaffected_group_ids
    status.impact_plan_path = str(write_run_record(workspace, run_id, plan.model_dump(mode="json")))
    if plan.unresolved_group_ids:
        status.overall_status = "unresolved"
        status.stages["impact_plan"] = "unresolved"
        status.unresolved_groups = plan.unresolved_group_ids
        status.failures.append(FailureRecord(
            stage="impact_plan", reason="ImpactPlanner and ImpactVerifier did not converge.",
        ))
        return status

    config = config if config is not None else generation_config()
    root = create_generation(
        workspace, new_generation_id(target_head), clone_active=True,
        source_generation=baseline_generation,
    )
    # A cloned baseline must not donate a successful execution journal.
    for filename in ("execution.json", "artifact_progress.json", ".last_refresh_sha", "facts.json"):
        (root / filename).unlink(missing_ok=True)
    save_snapshot(root, target)
    atomic_write_json(root / "impact_plan.json", plan.model_dump(mode="json"))
    save_recovery(
        root, mode="incremental", target_head=target_head,
        baseline_generation=baseline_generation, config=config,
    )
    return await _execute_incremental(workspace, root, target, plan, model, status, config)


def initialize_full_generation_metadata(
    workspace: Path,
    generation_root: Path,
    head_sha: str,
    status: RefreshStatus,
) -> dict[str, object]:
    """Render one final inventory from durable documents, without a model call."""
    started = time.monotonic()
    with refresh_stage(generation_root, status, "snapshot"):
        snapshot = build_workspace_snapshot(workspace, head_sha)
        save_snapshot(generation_root, snapshot)
    if status.stages.get("module_registry") != "skipped":
        with refresh_stage(generation_root, status, "module_registry", collect_failure=True):
            render_incremental_map(generation_root, snapshot)
            _write_registry(workspace, generation_root, status)
    status.duration_seconds = round(status.duration_seconds + time.monotonic() - started, 3)
    status.target_head = head_sha
    _write_refresh_status(generation_root, status)
    return snapshot
