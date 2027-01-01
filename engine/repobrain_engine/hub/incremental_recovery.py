"""Validate persisted incremental plans and execution checkpoints before resuming."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from .generation_snapshot import _load_snapshot_from_root

if TYPE_CHECKING:
    from .contracts import ImpactPlan

RECOVERY_SCHEMA_VERSION = 1


def read_json_object(path: Path) -> dict[str, object] | None:
    """Return a JSON object, treating corrupt recovery metadata as unusable."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _incremental_inputs_digest(plan: dict | None, snapshot: dict | None) -> str:
    """Bind the approved plan to its target, excluding the post-execution facts index."""
    if plan is None or snapshot is None:
        raise ValueError("Missing incremental plan or snapshot.")
    target = {k: v for k, v in snapshot.items() if k != "facts_digest"}
    return hashlib.sha256(json.dumps([plan, target], sort_keys=True).encode()).hexdigest()


def load_incremental_recovery(root: Path, record: dict) -> tuple[ImpactPlan, dict]:
    """Validate both discovery and actual resume against the same durable inputs."""
    from .contracts import ImpactPlan

    payload = read_json_object(root / "impact_plan.json")
    plan = ImpactPlan.from_persisted(payload)
    snapshot = _load_snapshot_from_root(root)
    if (
        record.get("schema_version") != RECOVERY_SCHEMA_VERSION
        or record.get("mode") != "incremental" or record.get("invalidated")
        or not isinstance(record.get("config"), dict)
        or not plan.run_id or not plan.baseline_generation or not plan.target_head
        or plan.baseline_generation in {".", "..", root.name}
        or Path(plan.baseline_generation).name != plan.baseline_generation
        or plan.baseline_generation != record.get("baseline_generation")
        or plan.target_head != record.get("target_head")
        or snapshot is None or snapshot.get("head_sha") != plan.target_head
        or record.get("inputs_digest") != _incremental_inputs_digest(payload, snapshot)
    ):
        raise ValueError("Saved incremental inputs do not match recovery journal.")

    baseline = _load_snapshot_from_root(root.parent / plan.baseline_generation)
    groups = snapshot.get("groups")
    if (not baseline or baseline.get("head_sha") != plan.baseline_head
            or not isinstance(baseline.get("groups"), dict) or not isinstance(groups, dict)):
        raise ValueError("Missing incremental group inventory or mismatched baseline.")
    _validate_planned_groups(plan, baseline, snapshot)
    execution = root / "execution.json"
    if execution.exists():
        states = (read_json_object(execution) or {}).get("group_states")
        if not isinstance(states, dict) or not states.keys() <= set(plan.affected_group_ids):
            raise ValueError("Execution journal disagrees with impact plan.")
        for key, row in states.items():
            allowed = ("success", "failed") if key in groups else ("skipped",)
            if not isinstance(row, dict) or row.get("state") not in allowed:
                raise ValueError("Invalid group execution checkpoint.")
    return plan, snapshot


def _validate_planned_groups(plan: ImpactPlan, baseline: dict, snapshot: dict) -> None:
    """Verify the bounded decision set, inherited documents and removed groups."""
    previous, groups = baseline["groups"], snapshot["groups"]
    affected = set(plan.affected_group_ids)
    decided = affected.union(plan.unaffected_group_ids)
    if not decided <= previous.keys() | groups.keys():
        raise ValueError("Unknown group in impact plan.")
    for candidate in plan.candidates:
        group = groups.get(candidate.group_id, previous.get(candidate.group_id))
        if (not isinstance(group, dict) or candidate.module != group.get("module")
                or candidate.group_name != group.get("group_name") or candidate.files != group.get("files")):
            raise ValueError("Planned candidate does not match its group inventory.")
    for inventory in (baseline, snapshot):
        owners = inventory.get("file_to_group")
        if not isinstance(owners, dict):
            raise ValueError("Missing source ownership inventory.")  # noqa: TRY004 - invalid saved plan
        for change in plan.changes:
            path = change.old_path if inventory is baseline and change.old_path else change.path
            if path in owners and owners[path] not in decided:
                raise ValueError("Missing impact decision for changed source owner.")

    for key, group in groups.items():
        if (not isinstance(group, dict) or group.get("group_id") != key
                or not group.get("artifact_path") or not group.get("module")):
            raise ValueError("Invalid target group.")
        if key not in affected:
            prior = previous.get(key)
            if not isinstance(prior, dict) or prior.get("artifact_path") != group["artifact_path"]:
                raise ValueError("Target group cannot inherit a baseline document.")
