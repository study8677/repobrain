"""Shared generation identity, Git checks, group layout and snapshot storage.

Read-side consumers can validate generation metadata without loading the
incremental planner, the refresh orchestrator, or a provider runtime.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path

from ._semantic_cache import WorkspaceSnapshot
from ._utils import redact_secrets, run_git
from .storage import active_generation_root, atomic_write_json

SNAPSHOT_SCHEMA_VERSION = 1
# Rebuild for normalized PHP imports, C# global using directives, spaced C/C++ includes, Go generics,
# Go declarations followed by a tab, and PHP namespaces with mixed-case keywords or a keyword line break.
GROUPING_VERSION = "functional-groups-v10"


class IncrementalRefreshError(RuntimeError):
    """Base class for actionable incremental-refresh failures."""


class DirtyWorktreeError(IncrementalRefreshError):
    """Raised when committed-only refresh would read dirty source files."""


def _run_git(
    workspace: Path, args: list[str], *, text: bool = True, timeout: float | None = None,
) -> subprocess.CompletedProcess:
    """Preserve binary path records for NUL-separated Git output."""
    return run_git(args, cwd=workspace, binary=not text, timeout=timeout)


def get_head_sha(workspace: Path) -> str:
    """Return HEAD or raise an actionable error."""
    result = _run_git(workspace, ["rev-parse", "HEAD"])
    if result.returncode != 0:
        raise IncrementalRefreshError(
            "RepoBrain incremental refresh requires a Git repository with a commit."
        )
    return result.stdout.strip()


def ensure_clean_worktree(workspace: Path) -> None:
    """Require a clean committed source tree, excluding RepoBrain outputs."""
    result = _run_git(
        workspace,
        [
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            ".",
            ":(exclude).repobrain",
            ":(exclude).repobrain/**",
        ],
    )
    if result.returncode != 0:
        raise IncrementalRefreshError(
            redact_secrets(result.stderr.strip()) or "Unable to inspect Git worktree state."
        )
    dirty = [line for line in result.stdout.splitlines() if line.strip()]
    if dirty:
        sample = redact_secrets("; ".join(dirty[:8]))
        raise DirtyWorktreeError(
            "RepoBrain committed-only refresh requires a clean worktree. "
            f"Commit, stash, or remove these changes first: {sample}"
        )


def _safe_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")
    return cleaned or "group"


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()


def _stable_group_id(module: str, group_name: str, files: Iterable[str]) -> str:
    identity = "\n".join(sorted(files))
    suffix = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:10]
    return f"{_safe_id(module)}::{_safe_id(group_name)}::{suffix}"


def _artifact_path(module: str, group_name: str, group_count: int) -> str:
    if group_count == 1:
        return f"agents/{_safe_id(module)}.md"
    return f"agents/{_safe_id(module)}/{_safe_id(group_name)}.md"


def check_group_paths(groups_by_module: Mapping[str, list[str]]) -> None:
    """Require one owner per path before scheduling any group writes."""
    owners: dict[str, tuple[str, str]] = {}
    for module, names in groups_by_module.items():
        for name in names:
            path = _artifact_path(module, name, len(names))
            if path in owners:
                other_module, other_group = owners[path]
                raise ValueError(
                    f"Module document path collision at {path}: "
                    f"module {other_module!r} (group {other_group!r}) and "
                    f"module {module!r} (group {name!r})."
                )
            owners[path] = module, name


def _load_snapshot_from_root(root: Path | None) -> dict[str, object] | None:
    if root is None:
        return None
    path = root / "snapshot.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        return None
    return WorkspaceSnapshot(payload, root=root)


def load_active_snapshot(workspace: Path) -> dict[str, object] | None:
    """Load the active generation's committed-source snapshot."""
    return _load_snapshot_from_root(active_generation_root(workspace))


def _group_inventory(workspace: Path, previous: Mapping[str, object] | None = None) -> dict[str, object]:
    """Build stable Agent groups and typed group dependency edges."""
    from repobrain_engine.hub.module_grouping import group_files, load_module_files
    from repobrain_engine.hub.scanner import discover_modules

    previous_groups = dict((previous or {}).get("groups", {}) or {})
    unused_previous = set(previous_groups)
    by_name: dict[tuple[str, str], list[str]] = defaultdict(list)
    by_file: dict[tuple[str, str], list[str]] = defaultdict(list)
    file_counts: dict[str, int] = {}
    for prior_id in sorted(previous_groups):
        prior = previous_groups[prior_id]
        module = prior.get("module")
        by_name[module, prior.get("group_name")].append(prior_id)
        prior_files = set(prior.get("files") or ())
        file_counts[prior_id] = len(prior_files)
        for path in prior_files:
            by_file[module, path].append(prior_id)
    raw_groups: list[tuple[str, object]] = []
    for module in discover_modules(workspace):
        files = load_module_files(workspace / module.directory, workspace, owned_paths=module.files, grouping_only=True)
        for group in group_files(files, workspace):
            raw_groups.append((module.identifier, group))

    module_groups: dict[str, list[str]] = defaultdict(list)
    for module, group in raw_groups:
        module_groups[module].append(group.name)
    check_group_paths(module_groups)

    groups: dict[str, dict[str, object]] = {}
    file_to_group: dict[str, str] = {}
    group_objects: dict[str, object] = {}
    for module, group in raw_groups:
        paths = sorted(source.rel_path for source in group.files)
        # Preserve exact prior identity first, then match by file overlap for
        # rename/split-safe continuity. An earlier overlap can consume an exact match.
        group_id = next((key for key in by_name.get((module, group.name), ()) if key in unused_previous), None)
        if group_id is None:
            current_set = set(paths)
            overlaps = Counter(
                key for path in current_set for key in by_file.get((module, path), ())
                if key in unused_previous
            )
            # Highest Jaccard score, then lexicographically smallest prior ID.
            if overlaps:
                _, group_id = min(
                    (-count / (len(current_set) + file_counts[key] - count), key)
                    for key, count in overlaps.items()
                )
        if group_id is None:
            group_id = _stable_group_id(module, group.name, paths)
        unused_previous.discard(group_id)

        artifact = _artifact_path(module, group.name, len(module_groups[module]))
        groups[group_id] = {
            "group_id": group_id,
            "module": module,
            "group_name": group.name,
            "files": paths,
            "artifact_path": artifact,
        }
        group_objects[group_id] = group
        for path in paths:
            file_to_group[path] = group_id

    provided_to_groups: dict[str, set[str]] = defaultdict(set)
    symbol_providers: dict[str, set[str]] = defaultdict(set)
    reference_tokens: dict[str, set[str]] = defaultdict(set)
    for group_id, group in group_objects.items():
        for source in group.files:
            provided = set(getattr(source.semantics, "provided_modules", []) or [])
            for value in (
                getattr(source, "package_identity", None),
                getattr(source.semantics, "module_name", None),
            ):
                if value:
                    provided.add(str(value))
            for name in provided:
                provided_to_groups[str(name)].add(group_id)
                reference_tokens[group_id].add(str(name))
            for symbol in getattr(source.semantics, "symbols", []) or []:
                if len(symbol.name) >= 4:
                    symbol_providers[symbol.name].add(group_id)
            reference_tokens[group_id].update(getattr(source, "imports_modules", []) or [])
            reference_tokens[group_id].update(re.findall(r"\b[A-Z][A-Z0-9_]{2,}\b", source.content))

    dependencies: dict[str, set[str]] = defaultdict(set)
    edge_reasons: dict[str, list[str]] = defaultdict(list)
    edge_types: dict[str, set[str]] = defaultdict(set)
    for group_id, group in group_objects.items():
        for source in group.files:
            imports = set(getattr(source, "imports_modules", []) or [])
            test_targets = set(getattr(source.semantics, "test_targets", []) or [])
            imports.update(test_targets)
            for imported in imports:
                for target_group in provided_to_groups.get(str(imported), set()):
                    if target_group == group_id:
                        continue
                    dependencies[group_id].add(target_group)
                    edge_reasons[f"{group_id}->{target_group}"].append(
                        f"{source.rel_path} references {imported}"
                    )
                    edge_types[f"{group_id}->{target_group}"].add(
                        "tests" if imported in test_targets else "imports"
                    )
            identifiers = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", source.content))
            for identifier in identifiers:
                for target_group in symbol_providers.get(identifier, set()):
                    if target_group == group_id:
                        continue
                    dependencies[group_id].add(target_group)
                    edge_reasons[f"{group_id}->{target_group}"].append(
                        f"{source.rel_path} references symbol {identifier}"
                    )
                    edge_types[f"{group_id}->{target_group}"].add("symbol_reference")

    reverse: dict[str, set[str]] = defaultdict(set)
    for source_group, target_groups in dependencies.items():
        for target_group in target_groups:
            reverse[target_group].add(source_group)

    return {
        "groups": groups,
        "file_to_group": file_to_group,
        "dependencies": {key: sorted(value) for key, value in dependencies.items()},
        "reverse_dependencies": {key: sorted(value) for key, value in reverse.items()},
        "edge_reasons": {key: sorted(set(value)) for key, value in edge_reasons.items()},
        "edge_types": {key: sorted(value) for key, value in edge_types.items()},
        "token_to_groups": {
            token: sorted(group_ids)
            for token, group_ids in _invert_reference_tokens(reference_tokens).items()
        },
        "_group_objects": group_objects,
    }


def _invert_reference_tokens(reference_tokens: Mapping[str, set[str]]) -> dict[str, set[str]]:
    inverted: dict[str, set[str]] = defaultdict(set)
    for group_id, tokens in reference_tokens.items():
        for token in tokens:
            normalized = str(token).strip()
            if normalized:
                inverted[normalized].add(group_id)
    return inverted


def _committed_blob_hashes(workspace: Path, head_sha: str) -> dict[str, str]:
    """Return content-addressed Git blob ids for the committed workspace tree."""
    result = _run_git(workspace, ["ls-tree", "-r", "-z", head_sha], text=False)
    if result.returncode != 0:
        raise IncrementalRefreshError(
            redact_secrets(os.fsdecode(result.stderr or b"").strip()) or "git ls-tree failed"
        )
    hashes: dict[str, str] = {}
    for record in result.stdout.split(b"\0"):
        if not record or b"\t" not in record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        fields = metadata.split()
        if len(fields) < 3 or fields[1] != b"blob":
            continue
        path = os.fsdecode(raw_path)
        if path == ".repobrain" or path.startswith(".repobrain/"):
            continue
        hashes[path] = os.fsdecode(fields[2])
    return hashes


def save_snapshot(root: Path, snapshot: Mapping[str, object]) -> Path:
    """Persist a snapshot in a generation."""
    path = root / "snapshot.json"
    if isinstance(snapshot, WorkspaceSnapshot) and snapshot.root is None:
        snapshot.save_cache(root)
    atomic_write_json(path, dict(snapshot))
    return path
