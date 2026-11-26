"""Refresh status, token usage, failure aggregation, and resume state helpers."""
from __future__ import annotations

import json
from pathlib import Path

from repobrain_engine.hub.contracts import (
    FailureRecord,
    RefreshStatus,
    TokenUsage,
)
from repobrain_engine.hub.storage import atomic_write_text


def _extract_result_usage(result: object) -> tuple[int, int, int, int]:
    """Extract (requests, input_tokens, output_tokens, total_tokens) from an Agents SDK run result."""
    raw_responses = getattr(result, "raw_responses", None)
    if not isinstance(raw_responses, (list, tuple)):
        return 0, 0, 0, 0
    requests = 0
    input_tokens = 0
    output_tokens = 0
    total_tokens = 0
    for response in raw_responses:
        usage = getattr(response, "usage", None)
        if usage is None:
            continue
        req = getattr(usage, "requests", 0) or 1
        inp = getattr(usage, "input_tokens", 0) or 0
        out = getattr(usage, "output_tokens", 0) or 0
        tot = getattr(usage, "total_tokens", 0) or (inp + out)
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (req, inp, out, tot)):
            continue
        requests += int(req)
        input_tokens += int(inp)
        output_tokens += int(out)
        total_tokens += int(tot)
    return requests, input_tokens, output_tokens, total_tokens


def _record_stage_usage(status: RefreshStatus, stage: str, result: object) -> None:
    """Accumulate LLM token usage for *stage* and the overall refresh run."""
    requests, input_tokens, output_tokens, total_tokens = _extract_result_usage(result)
    if requests == 0 and total_tokens == 0 and input_tokens == 0 and output_tokens == 0:
        return
    status.token_usage.add(
        requests=requests,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )
    stage_bucket = status.stage_token_usage.setdefault(stage, TokenUsage())
    stage_bucket.add(
        requests=requests,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
    )


def _mark_stage_failure(
    status: RefreshStatus,
    stage: str,
    reason: str,
    partial: bool,
) -> None:
    """Record a stage-level failure on the refresh status object."""
    next_state = "partial" if partial else "failed"
    current_state = status.stages.get(stage)
    status.stages[stage] = _combine_states(current_state, next_state)
    status.failures.append(
        FailureRecord(
            stage=stage,
            reason=reason,
        )
    )


def _mark_module_failure(
    status: RefreshStatus,
    module: str,
    group_name: str | None,
    reason: str,
    state: str,
) -> None:
    """Record a module- or group-level failure."""
    current_state = status.modules.get(module)
    status.modules[module] = _combine_states(current_state, state)
    status.failures.append(
        FailureRecord(
            stage="module_docs",
            module=module,
            group=group_name,
            reason=reason,
        )
    )


def _combine_states(
    current: str | None,
    new: str | None,
) -> str:
    """Combine two refresh states, keeping the more severe value."""
    priority = {
        None: 0,
        "skipped": 1,
        "success": 2,
        "partial": 3,
        "unresolved": 4,
        "failed": 5,
    }
    left = current if current in priority else "success"
    right = new if new in priority else "success"
    return left if priority[left] >= priority[right] else right


def _aggregate_states(
    states: list[str],
    skipped_state: str = "success",
) -> str:
    """Aggregate a list of refresh states into a single health status."""
    normalized = [
        skipped_state if state == "skipped" else state
        for state in states
        if state
    ]
    if not normalized:
        return skipped_state
    if "failed" in normalized:
        return "failed"
    if "unresolved" in normalized:
        return "unresolved"
    if "partial" in normalized:
        return "partial"
    if "success" in normalized:
        return "success"
    return skipped_state


def _write_refresh_status(rb_dir: Path, status: RefreshStatus) -> None:
    """Persist refresh status to ``.repobrain/status.json``."""
    status_path = rb_dir / "status.json"
    atomic_write_text(
        status_path,
        json.dumps(status.model_dump(mode="json"), ensure_ascii=False, indent=2),
    )


def _load_previous_refresh_status(rb_dir: Path) -> dict[str, object]:
    """Load a previous status.json payload without requiring new fields."""
    status_path = rb_dir / "status.json"
    try:
        payload = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    try:
        return RefreshStatus.model_validate(payload).model_dump(mode="json")
    except ValueError:
        return {}


def _refresh_artifact_valid(path: Path, *, allow_empty: bool = False) -> bool:
    """Require readable, structurally valid artifacts before reusing progress."""
    try:
        content = path.read_text(encoding="utf-8")
        if not content.strip() and not (allow_empty and path.suffix == ".jsonl"):
            return False
        if path.suffix == ".json":
            payload = json.loads(content)
            required_type = list if path.name == "module_registry.json" else dict
            return isinstance(payload, required_type)
        if path.suffix == ".jsonl":
            return all(isinstance(json.loads(line), dict) for line in content.splitlines() if line.strip())
        return True
    except (OSError, UnicodeError, ValueError):
        return False


def _agent_md_path(agents_dir: Path, module: str, group_name: str, group_count: int) -> Path:
    """Keep document layout stable when only some groups need to resume."""
    from repobrain_engine.hub.incremental import _artifact_path

    return agents_dir.parent / _artifact_path(module, group_name, group_count)


def _group_key(module: str, group_name: str) -> str:
    """Return the stable status key for a module group."""
    return f"{module}/{group_name}"


def _mark_group_completion(
    status: RefreshStatus,
    *,
    module: str,
    group_name: str,
    state: str,
    head_sha: str | None,
) -> None:
    """Record completion state for a single module group."""
    key = _group_key(module, group_name)
    status.groups[key] = state
    if head_sha:
        status.head_sha = head_sha
        status.group_head_shas[key] = head_sha


def _previous_group_success_at_head(
    previous_status: dict[str, object],
    module: str,
    group_name: str,
    current_sha: str | None,
) -> bool:
    """Return whether a group already succeeded at the current HEAD."""
    if not current_sha:
        return False
    key = _group_key(module, group_name)
    groups = previous_status.get("groups")
    if isinstance(groups, dict):
        if groups.get(key) != "success":
            return False
        group_head_shas = previous_status.get("group_head_shas")
        if isinstance(group_head_shas, dict):
            return group_head_shas.get(key) == current_sha
        return previous_status.get("head_sha") == current_sha
    return False


def _filter_completed_groups_for_head(
    *,
    module_entries: list,
    previous_status: dict[str, object],
    current_sha: str | None,
    refresh_status: RefreshStatus,
    agents_dir: Path,
) -> list:
    """Remove groups with successful status and durable documents at this HEAD."""
    if not current_sha or not previous_status:
        return module_entries

    filtered_entries: list = []
    for module, group_entries in module_entries:
        remaining_groups: list = []
        skipped_groups = 0
        for group_name, group, agent in group_entries:
            if _previous_group_success_at_head(
                previous_status,
                module,
                group_name,
                current_sha,
            ) and _refresh_artifact_valid(_agent_md_path(agents_dir, module, group_name, len(group_entries))):
                skipped_groups += 1
                _mark_group_completion(
                    refresh_status,
                    module=module,
                    group_name=group_name,
                    state="success",
                    head_sha=current_sha,
                )
                continue
            remaining_groups.append((group_name, group, agent))
        if remaining_groups:
            filtered_entries.append((module, remaining_groups))
        elif skipped_groups:
            refresh_status.modules[module] = "success"
            refresh_status.module_head_shas[module] = current_sha
    return filtered_entries
