"""Check local knowledge artifacts and their freshness against the current checkout."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


def _doctor_git(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Read Git without inheriting stdin or a platform-specific encoding."""
    return subprocess.run(
        ["git", *args],
        cwd=str(workspace),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
        check=False,
    )


def _git_commit_lag(workspace: Path, *, root: Path | None = None) -> str:
    """Return a human-readable freshness summary against git HEAD."""
    try:
        inside = _doctor_git(workspace, "rev-parse", "--is-inside-work-tree")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"git skipped ({type(exc).__name__})"
    if inside.returncode or inside.stdout.strip() != "true":
        return "git freshness skipped (not a git repository)"

    control = workspace / ".repobrain"
    if (control / "current.json").exists() or (control / "generations").is_dir():
        root = root or _active_knowledge_root(workspace)
        if root == control / "unavailable":
            return "no knowledge matches the current commit; run rb refresh"
        try:
            snapshot = json.loads((root / "snapshot.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return f"snapshot.json unreadable ({type(exc).__name__})"
        head = snapshot.get("head_sha") if isinstance(snapshot, dict) else None
        if not isinstance(head, str) or not re.fullmatch(
            r"[0-9a-f]{40}|[0-9a-f]{64}", head
        ):
            return "snapshot.json contains an invalid commit"
        from repobrain_engine.hub.versions import workspace_head

        if head != workspace_head(workspace):
            return f"knowledge from ancestor commit {head[:12]}; run rb refresh to update knowledge"
        return "0 commit(s) behind HEAD (knowledge matches current commit)"

    try:
        last_sha = (control / ".last_refresh_sha").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ".last_refresh_sha missing"
    except (OSError, UnicodeError) as exc:
        return f".last_refresh_sha unreadable ({type(exc).__name__})"
    if not last_sha:
        return ".last_refresh_sha empty"
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", last_sha):
        return ".last_refresh_sha invalid"
    try:
        result = _doctor_git(
            workspace, "rev-list", "--left-right", "--count", f"{last_sha}...HEAD"
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"git freshness unavailable ({type(exc).__name__})"
    if result.returncode:
        return f"git freshness unavailable (git rev-list exited {result.returncode})"
    counts = result.stdout.strip().split()
    if len(counts) != 2 or not all(count.isdecimal() for count in counts):
        return "git freshness unavailable (invalid count)"
    ahead, behind = (int(count) for count in counts)
    if ahead == 0 and behind == 0:
        return "0 commit(s) behind HEAD"
    if ahead == 0:
        return f"{behind} commit(s) behind HEAD"
    if behind == 0:
        return (
            f"knowledge from newer commit {last_sha[:12]} "
            f"({ahead} commit(s) ahead of HEAD); run rb refresh to update knowledge"
        )
    return (
        f"knowledge from divergent commit {last_sha[:12]} "
        f"({ahead} commit(s) ahead, {behind} commit(s) behind HEAD); "
        "run rb refresh to update knowledge"
    )


def _active_knowledge_root(workspace: Path) -> Path:
    """Resolve exact or ancestor knowledge; legacy flat data needs no engine."""
    control = workspace / ".repobrain"
    if (control / "current.json").exists() or (control / "generations").is_dir():
        try:
            from repobrain_engine.config import Settings
            from repobrain_engine.hub.refresh_lifecycle import generation_config
            from repobrain_engine.hub.versions import (
                select_ask_generation,
                workspace_head,
            )

            head = workspace_head(workspace)
            config = generation_config(
                Settings(
                    PROJECT_ROOT=str(workspace.resolve()),
                    _env_file=str(workspace / ".env"),
                )
            )
            selected = select_ask_generation(workspace, head, config) if head else None
            if selected is not None:
                return control / "generations" / selected["generation"]
            return control / "unavailable"
        except ImportError:
            # CLI-only installations cannot validate the engine's versions.
            return control / "unavailable"
    return control


def _status_health(root: Path) -> str:
    """Read failure counts from the generation selected for this check."""
    try:
        payload = json.loads((root / "status.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "status.json missing"
    except (ValueError, OSError) as exc:
        return f"status.json unreadable ({type(exc).__name__})"
    if not isinstance(payload, dict):
        return "status.json unreadable (not an object)"

    counts = {}
    for name in ("modules", "groups"):
        values = payload.get(name, {})
        if not isinstance(values, dict) or any(
            state not in ("success", "skipped", "partial", "failed", "unresolved")
            for state in values.values()
        ):
            return f"status.json unreadable (invalid {name})"
        counts[name] = sum(
            state not in ("success", "skipped") for state in values.values()
        )
    detail = (
        f"{counts['modules']} partial/failed module(s), "
        f"{counts['groups']} partial/failed group(s)"
    )
    if payload.get("overall_status", "success") != "success":
        return f"refresh incomplete, {detail}"
    return detail


def _current_scan_only_health(workspace: Path) -> tuple[str, str] | None:
    """Use the engine's read-only validation for a published scan-only index."""
    if not (workspace / ".repobrain" / "current.json").is_file():
        return None
    try:
        from repobrain_engine.hub.project_pipeline import describe_checkout

        status = describe_checkout(workspace)
        if status["state"] != "indexed" or status["scan_only"] is not True:
            return None
        from repobrain_engine.hub.context_index import load_checkout

        status = load_checkout("doctor", workspace, []).metadata()
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        # Keep normal knowledge warnings for unavailable engines and invalid indexes.
        return None
    if status["state"] != "indexed" or status["scan_only"] is not True:
        return None
    detail = (
        "scan-only index matches current commit; rb context can use it; "
        "no model-generated documents"
    )
    if status["dirty"]:
        return "⚠", f"{detail}; working tree has uncommitted changes"
    return "✓", detail


def _knowledge_health(workspace: Path) -> tuple[str, str]:
    """Check .repobrain artifact existence and health summaries."""
    control_dir = workspace / ".repobrain"
    scan_only_health = _current_scan_only_health(workspace)
    if scan_only_health is not None:
        return scan_only_health
    rb_dir = _active_knowledge_root(workspace)
    map_path = rb_dir / "map.md"
    agents_dir = rb_dir / "agents"
    missing = [
        label
        for label, exists in (
            (".repobrain/", control_dir.is_dir()),
            ("map.md", map_path.is_file()),
            ("agents/", agents_dir.is_dir()),
        )
        if not exists
    ]
    existence = "artifacts present" if not missing else f"missing {', '.join(missing)}"
    lag = _git_commit_lag(workspace, root=rb_dir)
    status = _status_health(rb_dir)
    degraded = not lag.startswith("0 commit(s)") and not lag.startswith(
        "git freshness skipped"
    )
    degraded = degraded or not status.startswith(
        "0 partial/failed module(s), 0 partial/failed group(s)"
    )
    prefix = "⚠" if missing or degraded else "✓"
    return prefix, f"{existence}; {lag}; {status}"
