"""Read project status and coordinate independent, process-isolated refreshes."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
import json
import os
from pathlib import Path
import subprocess
import sys

from repobrain_engine.hub._utils import redact_secrets, run_git
from repobrain_engine.hub.project_scope import resolve_scope, validate_checkout
from repobrain_engine.hub.refresh_lifecycle import load_baseline, read_json_object
from repobrain_engine.hub.storage import (
    control_root,
    read_current_pointer,
    refresh_lock,
)
from repobrain_engine.hub.versions import is_ancestor, workspace_head


_MEMBER_ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)


def _current_config(path: Path, pointer: dict) -> dict:
    generation = str(pointer["generation"])
    root = control_root(path) / "generations" / generation
    if generation in (".", "..") or root.resolve() != root:
        raise ValueError("Invalid knowledge generation path.")
    config = read_json_object(root / "refresh_config.json")
    if not config or not isinstance(config.get("scan_only"), bool):
        raise ValueError("Missing or invalid knowledge configuration.")
    return config


def describe_checkout(path: Path) -> dict:
    """Report the published pointer independently of model settings and pending runs."""
    validate_checkout(path)
    head = workspace_head(path)
    if head is None:
        raise ValueError("Cannot determine HEAD. A committed Git checkout is required.")
    status = run_git(
        [
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            ".",
            ":(exclude).repobrain",
            ":(exclude).repobrain/**",
        ],
        cwd=path,
    )
    if status.returncode:
        raise RuntimeError(status.stderr.strip() or "Could not inspect worktree.")
    result = {
        "status": "success",
        "head": head,
        "dirty": bool(status.stdout.strip()),
        "state": "unindexed",
        "knowledge_head": None,
        "scan_only": None,
    }
    pointer = read_current_pointer(path)
    control = control_root(path)
    if pointer is None:
        if (control / "current.json").exists():
            raise ValueError(
                "Invalid knowledge pointer. Check .repobrain/current.json."
            )
        if (control / "map.md").exists():
            result["state"] = "legacy"
        return result
    config = _current_config(path, pointer)
    saved_head = pointer.get("head_sha")
    if not isinstance(saved_head, str) or not saved_head:
        raise ValueError("Missing knowledge commit.")
    from repobrain_engine.hub.incremental import GROUPING_VERSION

    if (
        config.get("grouping_version") != GROUPING_VERSION
        or not load_baseline(path, config, pointer=pointer)[0]
    ):
        raise ValueError("Incompatible knowledge baseline.")
    state = "indexed"
    if saved_head != head:
        state = "stale" if is_ancestor(path, saved_head, head) else "diverged"
    result.update(state=state, knowledge_head=saved_head, scan_only=config["scan_only"])
    return result


def _status(key: str, path: Path) -> dict:
    try:
        return {"id": key, **describe_checkout(path)}
    except _MEMBER_ERRORS as exc:
        return {
            "id": key,
            "status": "failed",
            "state": "unavailable",
            "error": redact_secrets(exc),
        }


def _summary(rows: list[dict]) -> dict:
    return {"partial": any(row["status"] != "success" for row in rows), "repos": rows}


def project_status(
    workspace: Path | list[Path],
    *,
    project: str | None = None,
    repos: list[str] | None = None,
) -> dict:
    """Read active versions and Git state without initializing or updating any repository."""
    members = resolve_scope(workspace, project, repos)
    return _summary([_status(key, path) for key, path in members.items()])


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


def _refresh_one(path: Path, *, full: bool) -> dict:
    """Child process only. Check write policy under the same lock as publication."""
    from repobrain_engine.config import get_settings
    from repobrain_engine.hub.refresh_pipeline import _refresh_pipeline_generation_entry
    from repobrain_engine.hub.refresh_result import format_refresh_result

    validate_checkout(path)
    scan_only = get_settings().RB_REFRESH_SCAN_ONLY
    with refresh_lock(path):
        if scan_only:
            _protect_full_knowledge(path)
        status = asyncio.run(_refresh_pipeline_generation_entry(path, full=full))
        if status.exit_code:
            raise RuntimeError(format_refresh_result(status))
        pointer = read_current_pointer(path)
        if not pointer or pointer.get("head_sha") != status.target_head:
            raise RuntimeError(
                "Refresh did not publish knowledge for its target commit."
            )
        return {
            "refreshed_head": status.target_head,
            "mode": status.mode,
            "resumed": status.resumed,
            "duration_seconds": status.duration_seconds,
            "token_usage": status.token_usage.model_dump(mode="json"),
        }


def _refresh_member(key: str, path: Path, *, full: bool, scan_only: bool) -> dict:
    """Launch the installed engine, never a similarly named module in a checkout."""
    env = dict(
        os.environ,
        WORKSPACE_PATH=str(path),
        PROJECT_ROOT=str(path),
        PYTHONIOENCODING="utf-8",
    )
    if scan_only:
        env["RB_REFRESH_SCAN_ONLY"] = "1"
    cmd = [sys.executable, "-m", "repobrain_engine.hub.project_pipeline"]
    if full:
        cmd.append("--full")
    try:
        child = subprocess.run(
            cmd,
            cwd=Path(__file__).resolve().parents[2],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if child.returncode:
            message = redact_secrets(child.stderr.strip())[-1800:]
            raise RuntimeError(message or f"Refresh process exited {child.returncode}.")
        details = json.loads(child.stdout)
    except _MEMBER_ERRORS as exc:
        row = _status(key, path)
        row.update(status="failed", error=redact_secrets(exc))
        return row
    return {**_status(key, path), **details}


def refresh_project(
    workspace: Path | list[Path],
    *,
    project: str | None = None,
    repos: list[str] | None = None,
    full: bool = False,
    jobs: int = 2,
    scan_only: bool = False,
) -> dict:
    """Run at most jobs isolated refreshes. Preserve manifest order and every failure."""
    if jobs < 1:
        raise ValueError("--jobs must be positive.")
    members = resolve_scope(workspace, project, repos)

    def refresh(item: tuple[str, Path]) -> dict:
        return _refresh_member(*item, full=full, scan_only=scan_only)

    with ThreadPoolExecutor(max_workers=min(len(members), jobs)) as pool:
        return _summary(list(pool.map(refresh, members.items())))


if __name__ == "__main__":
    # Only the internal worker is dispatched here. It never discovers projects.
    try:
        with redirect_stdout(sys.stderr):
            payload = _refresh_one(
                Path(os.environ["WORKSPACE_PATH"]), full="--full" in sys.argv
            )
    except Exception as error:  # Process boundary, always fail closed.
        print(f"{type(error).__name__}: {redact_secrets(error)}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(payload))
