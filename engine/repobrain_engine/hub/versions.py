"""Read-only selection of completed local knowledge by committed Git version."""
from __future__ import annotations

import re
import subprocess
from itertools import groupby
from pathlib import Path

from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.refresh_lifecycle import load_baseline, read_json_object
from repobrain_engine.hub.storage import (
    GENERATION_SCHEMA_VERSION,
    control_root,
    historical_generation,
    read_current_pointer,
)


def workspace_head(workspace: Path) -> str | None:
    """Return a full commit id, or None outside a committed Git workspace."""
    try:
        result = run_git(["rev-parse", "HEAD"], cwd=workspace, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    if result.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        return value
    return None


def has_generations(workspace: Path) -> bool:
    """Distinguish generation-backed storage from the legacy flat layout."""
    root = control_root(workspace)
    return (root / "current.json").exists() or (root / "generations").is_dir()


def _saved_pointers(workspace: Path) -> list[dict]:
    """Find published versions, including completed pre-receipt generations.

    Unpublished interrupted candidates are never queryable. Older successful
    versions have no receipt; their full artifacts are validated by load_baseline
    before use. The active pointer remains the preferred copy.
    """
    active = read_current_pointer(workspace)
    pointers = [active] if active else []
    generations = control_root(workspace) / "generations"
    if not generations.is_dir():
        return pointers
    for root in sorted(generations.iterdir(), reverse=True):
        if not root.is_dir() or (active and root.name == active["generation"]):
            continue
        if not historical_generation(root) or not (root / "status.json").is_file():
            continue
        receipt = read_json_object(root / "published.json")
        if receipt is not None:
            if (
                receipt.get("schema_version") == GENERATION_SCHEMA_VERSION
                and receipt.get("generation") == root.name
            ):
                pointers.append(receipt)
            continue
        if (root / "published.json").exists():
            continue
        snapshot = read_json_object(root / "snapshot.json")
        if snapshot and snapshot.get("head_sha"):
            pointers.append({
                "schema_version": GENERATION_SCHEMA_VERSION,
                "generation": root.name,
                "head_sha": snapshot["head_sha"],
                "merkle_root": snapshot.get("merkle_root", ""),
            })
    return pointers


def _usable(workspace: Path, pointer: dict, config: dict, *, check_fingerprint: bool = True) -> bool:
    try:
        baseline, _ = load_baseline(
            workspace, config, pointer=pointer, check_fingerprint=check_fingerprint,
        )
    except RuntimeError:
        return False
    return baseline is not None


def find_exact_generation(workspace: Path, head_sha: str, config: dict) -> dict | None:
    """Find complete, compatible knowledge for exactly this commit."""
    for pointer in _saved_pointers(workspace):
        if pointer.get("head_sha") == head_sha and _usable(workspace, pointer, config):
            return pointer
    return None


def select_refresh_baseline(workspace: Path, head_sha: str, config: dict) -> dict | None:
    """Prefer exact knowledge, then the nearest usable ancestor, never a sibling."""
    # A corrupt current.json still needs explicit repair. A damaged unrelated
    # branch, however, must not prevent reuse of a healthy exact version.
    active = read_current_pointer(workspace)
    if active is not None:
        if active.get("head_sha") == head_sha:
            load_baseline(workspace, config)
        exact = find_exact_generation(workspace, head_sha, config)
        if exact is not None:
            return exact
    load_baseline(workspace, config)
    return select_ask_generation(workspace, head_sha, config, check_fingerprint=True)


def is_ancestor(workspace: Path, saved_head: str, head_sha: str) -> bool:
    """Accept only a commit on the current history, including HEAD itself."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", saved_head):
        return False
    result = run_git(["merge-base", "--is-ancestor", saved_head, head_sha], cwd=workspace, timeout=5)
    return result.returncode == 0


_COMMIT_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_ANCESTOR_SCAN_LIMIT = 5000


def _ancestor_distances(workspace: Path, head_sha: str, candidates: set[str]) -> dict[str, int]:
    """Resolve ancestor candidates and compute true ``saved_head..head_sha`` commit counts.

    Uses a single ``git rev-list`` scan to filter out non-ancestors (sibling
    branches) in O(1), then measures exact ``rev-list --count`` for each
    confirmed ancestor so merge-heavy histories rank candidates accurately.
    """
    if not candidates:
        return {}
    confirmed_ancestors: set[str] = set()
    scan = run_git(["rev-list", f"--max-count={_ANCESTOR_SCAN_LIMIT}", head_sha], cwd=workspace, timeout=10)
    if scan.returncode == 0:
        lines = scan.stdout.splitlines()
        reachable = set(lines)
        confirmed_ancestors.update(candidates & reachable)
        if len(lines) >= _ANCESTOR_SCAN_LIMIT:
            for saved_head in candidates - confirmed_ancestors:
                if is_ancestor(workspace, saved_head, head_sha):
                    confirmed_ancestors.add(saved_head)
    else:
        for saved_head in candidates:
            if is_ancestor(workspace, saved_head, head_sha):
                confirmed_ancestors.add(saved_head)

    distances: dict[str, int] = {}
    for saved_head in confirmed_ancestors:
        distance = run_git(["rev-list", "--count", f"{saved_head}..{head_sha}"], cwd=workspace, timeout=5)
        if distance.returncode == 0:
            distances[saved_head] = int(distance.stdout.strip())
    return distances


def _preferred_generation(
    workspace: Path, pointers: list[dict], config: dict, *, check_fingerprint: bool,
) -> dict | None:
    for pointer in pointers:
        if _usable(workspace, pointer, config):
            return pointer
    if not check_fingerprint:
        for pointer in pointers:
            if _usable(workspace, pointer, config, check_fingerprint=False):
                return pointer
    return None


def select_ask_generation(
    workspace: Path, head_sha: str, config: dict, *, check_fingerprint: bool = False,
) -> dict | None:
    """Read exact knowledge or the nearest compatible ancestor, never a sibling.

    Unlike refresh selection, damage to an unrelated active generation does
    not prevent using a healthy ancestor for a read-only question. At the
    same distance, prefer a generation built with the exact settings.
    """
    pointers = _saved_pointers(workspace)
    if not pointers:
        return None

    # 1. Exact commit matches first (zero extra git subprocesses).
    exact_candidates: list[dict] = []
    other_candidates: list[tuple[str, dict]] = []
    for pointer in pointers:
        saved_head = pointer.get("head_sha")
        if not isinstance(saved_head, str) or not _COMMIT_SHA_RE.fullmatch(saved_head):
            continue
        if saved_head == head_sha:
            exact_candidates.append(pointer)
        else:
            other_candidates.append((saved_head, pointer))

    exact = _preferred_generation(
        workspace, exact_candidates, config, check_fingerprint=check_fingerprint,
    )
    if exact is not None or not other_candidates:
        return exact

    # 2. Batch-resolve ancestor distances in one git rev-list call, then validate
    #    from nearest to farthest and stop at the first healthy generation.
    distances = _ancestor_distances(
        workspace,
        head_sha,
        {saved_head for saved_head, _ in other_candidates},
    )
    ranked = sorted(
        (
            (distances[saved_head], idx, pointer)
            for idx, (saved_head, pointer) in enumerate(other_candidates)
            if saved_head in distances
        ),
        key=lambda item: (item[0], item[1]),
    )
    for _, candidates in groupby(ranked, key=lambda item: item[0]):
        preferred = _preferred_generation(
            workspace, [pointer for _, _, pointer in candidates], config,
            check_fingerprint=check_fingerprint,
        )
        if preferred is not None:
            return preferred
    return None


def context_pointer(workspace: Path, head_sha: str) -> dict | None:
    """Select a published structural snapshot on this history, regardless of model."""
    if not has_generations(workspace):
        return None
    current = control_root(workspace) / "current.json"
    if current.exists() and read_current_pointer(workspace) is None:
        raise ValueError("Damaged knowledge pointer. Run rb-refresh --full.")
    pointers = _saved_pointers(workspace)
    for pointer in pointers:
        if pointer.get("head_sha") == head_sha:
            return pointer
    candidates = {
        p["head_sha"] for p in pointers
        if isinstance(p.get("head_sha"), str) and _COMMIT_SHA_RE.fullmatch(p["head_sha"])
    }
    distances = _ancestor_distances(workspace, head_sha, candidates)
    return min(
        (p for p in pointers if isinstance(p.get("head_sha"), str) and p["head_sha"] in distances),
        key=lambda p: distances[p["head_sha"]],
        default=None,
    )
