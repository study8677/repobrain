"""Selection and durable recovery metadata for automatic knowledge refresh."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from repobrain_engine.config import Settings

    from .contracts import ImpactPlan, RefreshStatus

from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    control_root,
    promote_generation,
    read_current_pointer,
)

from .generation_snapshot import (
    GROUPING_VERSION,
    _load_snapshot_from_root,
    ensure_clean_worktree,
    get_head_sha,
    save_snapshot,
)

RECOVERY_SCHEMA_VERSION = 1


def _current_config(path: Path, pointer: dict) -> dict:
    generation = str(pointer["generation"])
    root = control_root(path) / "generations" / generation
    if generation in (".", "..") or root.resolve() != root:
        raise ValueError("Invalid knowledge generation path.")
    config = read_json_object(root / "refresh_config.json")
    if not config or not isinstance(config.get("scan_only"), bool):
        raise ValueError("Missing or invalid knowledge configuration.")
    return config


def _protect_full_knowledge(path: Path) -> None:
    """Scan-only must never displace model-generated knowledge, even with --full."""
    pointer = read_current_pointer(path)
    if pointer is not None:
        if _current_config(path, pointer)["scan_only"]:
            return
    elif not any(
        (control_root(path) / name).exists() for name in ("current.json", "map.md")
    ):
        return
    raise ValueError(
        "Refusing scan-only replacement of existing knowledge. "
        "Run a model-backed refresh or exclude this repository."
    )


def scan_only_enabled(settings: Settings) -> bool:
    """Use the same scan mode when fingerprinting, guarding and executing a build."""
    raw = os.environ.get("RB_REFRESH_SCAN_ONLY")
    if raw is None:
        return bool(settings.RB_REFRESH_SCAN_ONLY)
    return raw.lower().strip() in {"1", "true", "yes", "on", "y", "t"}


def generation_config(
    settings: Settings | None = None, *, grouping_version: str = GROUPING_VERSION,
) -> dict[str, object]:
    """Fingerprint output-affecting settings without persisting credentials."""
    from repobrain_engine.config import get_settings

    settings = settings if settings is not None else get_settings()
    scan_only = scan_only_enabled(settings)
    backend = "api" if settings.OPENAI_BASE_URL or settings.OPENAI_API_KEY else "host"
    values = {
        "schema_version": RECOVERY_SCHEMA_VERSION,
        "grouping_version": grouping_version,
        "scan_only": scan_only,
        "backend": backend,
        "model": settings.OPENAI_MODEL if backend == "api" else settings.RB_HOST_MODEL,
        "endpoint": settings.OPENAI_BASE_URL if backend == "api" else "",
        "host_runner": settings.RB_HOST_RUNNER if backend == "host" else "",
        "host_command": settings.RB_HOST_COMMAND if backend == "host" else "",
        "host_output_mode": settings.RB_HOST_OUTPUT_MODE if backend == "host" else "",
        "context_limit": settings.RB_HOST_MAX_CONTEXT_CHARS,
        "limits": {name: os.environ.get(name, "") for name in (
            "RB_SCAN_MAX_FILES", "RB_SCAN_TIMEOUT_SECONDS", "RB_SCAN_SAMPLE_FILES",
            "RB_KNOWLEDGE_GRAPH_FILE_LIMIT", "RB_SEMANTIC_FILE_LIMIT",
            "RB_AUTO_SPLIT_THRESHOLD", "RB_MAX_GROUP_CHARS", "RB_MAX_FILES_PER_GROUP",
        )} | {"RB_REASONING_EFFORT": settings.RB_REASONING_EFFORT},
    }
    if not scan_only:
        from .group_facts import FACTS_VERSION, facts_enabled

        if facts_enabled(settings):
            values["facts_version"] = FACTS_VERSION
    # Preserve existing fingerprints when compact generation is disabled.
    if not scan_only and settings.RB_MODULE_DOC_TARGET_CHARS:
        from repobrain_engine.hub.agents import _COMPACT_MODULE_TEMPLATE

        values["compact_module_doc"] = {
            "target_chars": settings.RB_MODULE_DOC_TARGET_CHARS,
            "prompt": _COMPACT_MODULE_TEMPLATE,
        }
    fingerprint = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()
    # Only the fingerprint and generation kind are written: command templates
    # can themselves contain credentials, so do not persist the raw values.
    return {"schema_version": RECOVERY_SCHEMA_VERSION, "fingerprint": fingerprint,
            "scan_only": scan_only, "grouping_version": grouping_version}


def read_json_object(path: Path) -> dict[str, object] | None:
    """Return a JSON object, treating corrupt recovery metadata as unusable."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def valid_artifact(path: Path) -> bool:
    """A completion marker alone never proves an artifact was saved.

    Reads in bounded chunks through EOF so large Markdown files are validated
    for both non-emptiness and full UTF-8 integrity without loading the whole
    file into memory.
    """
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        has_non_whitespace = False
        with path.open("r", encoding="utf-8") as handle:
            while True:
                chunk = handle.read(4096)
                if not chunk:
                    break
                if not has_non_whitespace and chunk.strip():
                    has_non_whitespace = True
        return has_non_whitespace
    except (OSError, UnicodeError):
        return False


def load_baseline(
    workspace: Path,
    config: dict[str, object],
    *,
    pointer: dict | None = None,
    check_fingerprint: bool = True,
) -> tuple[dict | None, dict | None]:
    """Distinguish absent/scan-only knowledge from a damaged active generation."""

    pointer = pointer if pointer is not None else read_current_pointer(workspace)
    pointer_path = control_root(workspace) / "current.json"
    if pointer is None:
        if pointer_path.exists():
            raise RuntimeError("Knowledge baseline is damaged. Run `rb-refresh --full` to rebuild it.")
        return None, None
    generation = str(pointer.get("generation", ""))
    if generation in {"", ".", ".."} or Path(generation).name != generation:
        raise RuntimeError("Knowledge generation is damaged. Run `rb-refresh --full` to rebuild it.")
    root = control_root(workspace) / "generations" / generation
    snapshot = _load_snapshot_from_root(root)
    if (snapshot is None or snapshot.get("head_sha") != pointer.get("head_sha")
            or not isinstance(snapshot.get("groups"), dict)
            or not isinstance(snapshot.get("file_to_group"), dict)):
        raise RuntimeError("Knowledge snapshot is damaged. Run `rb-refresh --full` to rebuild it.")
    from repobrain_engine.hub.contracts import RefreshStatus

    status = read_json_object(root / "status.json")
    try:
        health = RefreshStatus.model_validate(status)
    except (ValueError, TypeError):
        health = None
    if health is None or health.overall_status != "success":
        raise RuntimeError("Knowledge status is damaged or incomplete. Run `rb-refresh --full` to rebuild it.")
    if health.head_sha and health.head_sha != pointer.get("head_sha"):
        raise RuntimeError("Knowledge status does not match its commit. Run `rb-refresh --full` to rebuild it.")
    prior_config = read_json_object(root / "refresh_config.json")
    if (root / "refresh_config.json").exists() and prior_config is None:
        raise RuntimeError("Knowledge configuration record is damaged. Run `rb-refresh --full` to rebuild it.")
    if prior_config is not None and (
        prior_config.get("schema_version") != RECOVERY_SCHEMA_VERSION
        or not isinstance(prior_config.get("fingerprint"), str)
        or len(prior_config["fingerprint"]) != 64
        or not isinstance(prior_config.get("scan_only"), bool)
        or not isinstance(prior_config.get("grouping_version"), str)
    ):
        raise RuntimeError("Knowledge configuration record is damaged. Run `rb-refresh --full` to rebuild it.")
    if prior_config is not None:
        expected_fields = config.keys() if check_fingerprint else config.keys() - {"fingerprint"}
        if prior_config.keys() != config.keys() or any(
            prior_config[key] != config[key] for key in expected_fields
        ):
            return None, None
    if snapshot.get("grouping_version") != config["grouping_version"]:
        return None, None
    if check_fingerprint and (health.stages.get("facts") == "success" or "facts_digest" in snapshot):
        from .group_facts import validate_facts_index

        if not validate_facts_index(root, snapshot):
            raise RuntimeError("Knowledge facts index is damaged. Run `rb-refresh --full` to rebuild it.")
    if not config["scan_only"]:
        stages = status.get("stages", {})
        if (
            health.mode != "incremental"
            and isinstance(stages, dict)
            and stages.get("module_docs") == "skipped"
            and (
                snapshot["groups"] or not valid_artifact(root / "map.md")
            )
        ):
            return None, None
        if not valid_artifact(root / "map.md") or any(
            not isinstance(group, dict) or not valid_artifact(root / str(group.get("artifact_path", "")))
            for group in snapshot["groups"].values()
        ):
            raise RuntimeError("Knowledge documents are missing. Run `rb-refresh --full` to rebuild them.")
    return pointer, snapshot


def save_recovery(root: Path, *, mode: str, target_head: str,
                  baseline_generation: str | None, config: dict[str, object]) -> None:
    """Save enough identity to prevent mixing progress from different runs."""
    record = {
        "schema_version": RECOVERY_SCHEMA_VERSION, "mode": mode,
        "target_head": target_head, "baseline_generation": baseline_generation,
        "config": config,
    }
    if mode == "incremental":
        record["inputs_digest"] = _incremental_inputs_digest(
            read_json_object(root / "impact_plan.json"), _load_snapshot_from_root(root),
        )
    atomic_write_json(root / "resume.json", record)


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
            raise ValueError("Missing source ownership inventory.")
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


def find_recovery(workspace: Path, *, target_head: str,
                  baseline_generation: str | None, config: dict[str, object]) -> tuple[Path, str] | None:
    """Find the newest safe task; old or corrupt journals are never reused."""
    generations = control_root(workspace) / "generations"
    if not generations.is_dir():
        return None
    active = (read_current_pointer(workspace) or {}).get("generation")
    for root in sorted(generations.iterdir(), reverse=True):
        if not root.is_dir() or root.name in (baseline_generation, active):
            continue
        record = read_json_object(root / "resume.json")
        if not record or record.get("schema_version") != RECOVERY_SCHEMA_VERSION:
            continue
        if (record.get("target_head") != target_head
                or record.get("baseline_generation") != baseline_generation
                or record.get("config") != config or record.get("invalidated")):
            continue
        mode = record.get("mode")
        if mode == "full":
            return root, mode
        if mode != "incremental":
            continue
        try:
            load_incremental_recovery(root, record)
        except (OSError, ValueError, TypeError):
            continue
        return root, mode
    return None


def ensure_publishable(workspace: Path, root: Path, target_head: str) -> None:
    """Require a readable generation and unchanged sources before switching readers."""

    try:
        config = read_json_object(root / "refresh_config.json")
        if config is None:
            raise RuntimeError("Missing refresh configuration for candidate generation.")
        pointer = {"generation": root.name, "head_sha": target_head}
        if load_baseline(workspace, config, pointer=pointer)[0] is None:
            raise RuntimeError("Candidate generation is incomplete or incompatible.")
        ensure_clean_worktree(workspace)
        if get_head_sha(workspace) != target_head:
            raise RuntimeError("HEAD changed during refresh; run `rb-refresh` again.")
    except Exception:
        record = read_json_object(root / "resume.json") or {}
        record["invalidated"] = True
        atomic_write_json(root / "resume.json", record)
        raise


def publish_candidate(
    workspace: Path,
    root: Path,
    snapshot: dict,
    status: RefreshStatus,
    config: dict[str, object],
) -> None:
    """Validate and publish a prepared candidate, with the generation pinned."""
    from .refresh_state import _write_refresh_status, fail_candidate

    target = str(snapshot["head_sha"])
    stage = "publication"
    try:
        if status.failures or status.overall_status != "success":
            raise RuntimeError("Cannot publish incomplete refresh work.")
        if not config["scan_only"]:
            from .group_facts import facts_enabled, finalize_facts

            if facts_enabled():
                stage = "facts"
                finalize_facts(workspace, root, snapshot, status)
                save_snapshot(root, snapshot)
                status.stages[stage] = "success"
                stage = "publication"

        atomic_write_json(root / "refresh_config.json", config)
        _write_refresh_status(root, status)
        ensure_publishable(workspace, root, target)
        atomic_write_text(root / ".last_refresh_sha", target)
        promote_generation(
            workspace,
            generation=root.name,
            head_sha=target,
            merkle_root=str(snapshot.get("merkle_root", "")),
        )
    except (Exception, asyncio.CancelledError) as exc:
        # A maintenance or diagnostic error after the atomic pointer switch
        # must not corrupt an already published generation.
        if (read_current_pointer(workspace) or {}).get("generation") != root.name:
            fail_candidate(root, status, stage, exc)
        raise
