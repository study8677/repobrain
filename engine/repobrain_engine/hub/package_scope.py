"""Declared npm package consumers and producers across selected checkouts.

This is a static manifest lookup. It reads the root ``package.json`` of each
member of the resolved project scope and compares exact strings. A directory
name, a README mention or a lockfile entry never counts as a declaration.

Runtime and development declarations stay in separate buckets, and no attempt
is made to pick a single producer when several declare the same package name.
Nothing here installs packages, runs package scripts or resolves transitive
dependencies.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from repobrain_engine.hub._utils import redact_secrets
from repobrain_engine.hub.project_scope import resolve_scope

MANIFEST = "package.json"
RUNTIME = "dependencies"
DEV = "devDependencies"

_MAX_MANIFEST_BYTES = 1024 * 1024


def _validate_name(name: Any) -> None:
    if (
        not isinstance(name, str)
        or not name
        or name != name.strip()
        or any(character.isspace() for character in name)
    ):
        raise ValueError("Package name must be a non-empty string without whitespace.")


def _read_manifest(member: Path) -> dict[str, Any]:
    """Read one root manifest, refusing symlinks and oversized files."""
    path = member / MANIFEST
    if path.is_symlink():
        raise ValueError(f"Refusing symlinked {MANIFEST}.")
    if not path.is_file():
        raise ValueError(f"No root {MANIFEST}.")
    resolved = path.resolve()
    if not resolved.is_relative_to(member.resolve()):
        raise ValueError(f"{MANIFEST} resolves outside the repository.")
    if resolved.stat().st_size > _MAX_MANIFEST_BYTES:
        raise ValueError(f"{MANIFEST} is larger than 1 MiB.")
    payload = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{MANIFEST} must be a JSON object.")
    return payload


def _declares(payload: dict[str, Any], section: str, name: str) -> bool:
    block = payload.get(section)
    return isinstance(block, dict) and name in block


def find_package_consumers(
    workspace: Path | list[Path],
    name: str,
    project: str | None = None,
    repos: list[str] | None = None,
    *,
    discover: bool = True,
) -> dict[str, Any]:
    """Report who declares ``name`` and who publishes it.

    Evidence is always a repository id plus the manifest path. ``--repo``
    selection applies to the whole lookup, so a narrowed scope can never report
    a declaration from an unselected member.
    """
    _validate_name(name)
    members = resolve_scope(workspace, project, repos, discover=discover)
    consumers: list[dict[str, str]] = []
    dev_consumers: list[dict[str, str]] = []
    producers: list[dict[str, str]] = []
    unreadable: list[dict[str, str]] = []
    for repo, root in sorted(members.items()):
        try:
            payload = _read_manifest(root)
        except (OSError, ValueError) as error:
            unreadable.append(
                {
                    "repo": repo,
                    "manifest": MANIFEST,
                    "reason": redact_secrets(str(error)),
                }
            )
            continue
        if payload.get("name") == name:
            producers.append({"repo": repo, "manifest": MANIFEST})
        if _declares(payload, RUNTIME, name):
            consumers.append({"repo": repo, "manifest": MANIFEST, "section": RUNTIME})
        if _declares(payload, DEV, name):
            dev_consumers.append({"repo": repo, "manifest": MANIFEST, "section": DEV})
    return {
        "package": name,
        "scope": sorted(members),
        "consumers": consumers,
        "dev_consumers": dev_consumers,
        "producers": producers,
        "ambiguous": [row["repo"] for row in producers] if len(producers) > 1 else [],
        "unreadable": unreadable,
    }
