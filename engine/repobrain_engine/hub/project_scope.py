"""Resolve one Git checkout or an explicit set of local checkouts."""

from __future__ import annotations

import json
import re
from pathlib import Path

from repobrain_engine.hub._utils import redact_secrets, run_git

_ID = re.compile(r"[\w][\w.-]{0,127}")


def _git_root(path: Path) -> Path:
    if not path.is_dir():
        raise ValueError(f"Workspace does not exist or is not a directory: {path}")
    result = run_git(["rev-parse", "--show-toplevel"], cwd=path, timeout=5)
    if result.returncode or not result.stdout.strip():
        reason = redact_secrets(result.stderr.strip())
        raise ValueError(
            f"Expected a Git checkout or --project MANIFEST at {path}. {reason}"
        )
    return Path(result.stdout.rstrip("\r\n")).resolve()


def validate_checkout(path: Path) -> None:
    """Reject missing members, subdirectories and redirected control directories."""
    if _git_root(path) != path:
        raise ValueError(f"Project member must be a Git checkout root: {path}")
    control = path / ".repobrain"
    for item in (
        control,
        control / "current.json",
        control / "generations",
        control / "refresh.lock",
    ):
        if item.resolve() != item:
            raise ValueError(f"Refusing redirected RepoBrain storage: {item}")
    if control.exists() and not control.is_dir():
        raise ValueError(f"Expected a directory: {control}")


def _members(manifest: Path, *, boundary: Path | None) -> dict[str, Path]:
    if boundary is not None and manifest.resolve() != manifest:
        raise ValueError(
            "An automatically discovered project manifest cannot be a symlink."
        )
    if not manifest.is_file():
        raise ValueError(f"Project manifest not found: {manifest}")
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Project manifest must be a JSON object.")  # noqa: TRY004 - malformed JSON content is a value error
    if not isinstance(payload.get("project"), str) or not payload["project"].strip():
        raise ValueError("Project manifest requires a non-empty 'project' name.")
    entries = payload.get("members")
    if not isinstance(entries, list) or not entries:
        raise ValueError("Project manifest requires a non-empty 'members' array.")
    base = manifest.parent
    if base.name == ".repobrain":
        base = base.parent
    members: dict[str, Path] = {}
    roots: set[Path] = set()
    for index, entry in enumerate(entries):
        member = f"members[{index}]"
        if not isinstance(entry, dict):
            raise ValueError(  # noqa: TRY004 - malformed JSON content is a value error
                f"{member}: Each project member must be an object with 'id' and 'root'."
            )
        key, location = entry.get("id"), entry.get("root")
        if not isinstance(key, str) or not _ID.fullmatch(key):
            raise ValueError(
                f"{member}.id: Invalid repository id. "
                "Use letters, digits, dots, dashes and underscores."
            )
        if key in members:
            raise ValueError(f"{member}.id: Duplicate repository id: {key}")
        if not isinstance(location, str) or not location.strip():
            raise ValueError(f"{member}.root: Repository {key} requires a non-empty 'root'.")
        path = (base / Path(location).expanduser()).resolve()
        if boundary is not None and not path.is_relative_to(boundary):
            raise ValueError(
                f"{member}.root: Repository {key} is outside the workspace. "
                "Pass --project with a trusted manifest to include external checkouts."
            )
        if path in roots:
            raise ValueError(f"{member}.root: Duplicate Git checkout for repository {key}.")
        members[key] = path
        roots.add(path)
    return members


def resolve_scope(
    workspace: Path | list[Path],
    project: str | None = None,
    repos: list[str] | None = None,
    *,
    discover: bool = True,
) -> dict[str, Path]:
    """Resolve aliases deterministically without walking sibling directories.

    Explicit manifest files may list external checkouts. The workspace-local
    .repobrain/project.json is restricted to descendants of that workspace.
    Missing members stay in the result so callers can report partial coverage.
    """
    if isinstance(workspace, list):
        if project is not None or not discover or not workspace:
            raise ValueError(
                "Use explicit checkout paths separately from a project manifest."
            )
        members = {}
        for entry in workspace:
            path = entry.expanduser().resolve()
            key = path.name
            if not _ID.fullmatch(key) or key in members:
                raise ValueError(
                    "Repeated --workspace requires distinct checkout names made of letters, digits, "
                    "dots, dashes and underscores. Use --project to assign aliases."
                )
            members[key] = path
    else:
        workspace = workspace.expanduser().resolve()
        local = workspace / ".repobrain" / "project.json"
        if project is not None:
            members = _members(Path(project).expanduser().resolve(), boundary=None)
        elif discover and (local.exists() or local.is_symlink()):
            members = _members(local, boundary=workspace)
        else:
            root = _git_root(workspace)
            if not discover and root != workspace:
                raise ValueError(
                    "An explicitly scoped workspace must be a Git checkout root."
                )
            members = {root.name if _ID.fullmatch(root.name) else "root": root}
    if repos is None:
        return members
    if not repos or not all(
        isinstance(key, str) and _ID.fullmatch(key) for key in repos
    ):
        raise ValueError("Specify at least one valid repository id.")
    if len(set(repos)) != len(repos):
        raise ValueError("Duplicate --repo selections.")
    unknown = set(repos) - members.keys()
    if unknown:
        raise ValueError(f"Unknown repository id(s): {', '.join(sorted(unknown))}")
    return {key: members[key] for key in repos}
