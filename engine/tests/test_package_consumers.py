"""Prototype the declared-manifest package lookup on a temporary project.

Per #200 this stays a test-local lookup for now: it reads each selected
member's root ``package.json`` and matches exact package names, so a
directory name, a README mention or a lockfile entry never counts as a
declaration. A supported engine API can be discussed separately.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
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
        raise ValueError(f"{MANIFEST} must be a JSON object.")  # noqa: TRY004 - malformed JSON content is a value error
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


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def shop(tmp_path):
    """Build a project whose checkout names disagree with package names."""

    def _build(*, extra_producer=False, broken=False):
        members = {
            "payments-client": {
                "name": "payments-client",
                "dependencies": {"@shop/refunds": "^1.0.0", "@shop/refund-sdk": "2.0.0"},
            },
            # A repository named after the package that never declares it.
            "refunds": {"name": "refunds", "dependencies": {"left-pad": "1.0.0"}},
            "sdk": {"name": "@shop/refunds"},
            "tooling": {"name": "tooling", "devDependencies": {"@shop/refunds": "1.0.0"}},
            "similar": {"name": "similar", "dependencies": {"@shop/refunds2": "1.0.0"}},
            # Decoys that mention the package without declaring it.
            "docs-only": {"name": "docs-only", "dependencies": {"left-pad": "1.0.0"}},
            "lockfile-only": {"name": "lockfile-only", "dependencies": {"left-pad": "1.0.0"}},
        }
        if extra_producer:
            members["sdk-fork"] = {"name": "@shop/refunds"}
        for repo, payload in members.items():
            _write(tmp_path / repo / "package.json", payload)
        _write(
            tmp_path / "docs-only" / "README.md",
            "Install `@shop/refunds` from the private registry.\n",
        )
        _write(
            tmp_path / "lockfile-only" / "package-lock.json",
            {"packages": {"node_modules/@shop/refunds": {"version": "1.0.0"}}},
        )
        if broken:
            _write(tmp_path / "broken" / "package.json", "{not json")
            members["broken"] = {"name": "broken"}
        _write(
            tmp_path / ".repobrain" / "project.json",
            {
                "project": "shop",
                "members": [{"id": repo, "root": repo} for repo in members],
            },
        )
        return tmp_path

    return _build


def test_consumer_needs_an_exact_runtime_declaration(shop):
    doc = find_package_consumers(shop(), "@shop/refunds")
    assert doc["package"] == "@shop/refunds"
    assert doc["consumers"] == [
        {"repo": "payments-client", "manifest": "package.json", "section": "dependencies"}
    ]
    assert doc["producers"] == [{"repo": "sdk", "manifest": "package.json"}]
    assert doc["ambiguous"] == []
    assert doc["unreadable"] == []
    # A checkout named after the package and a look-alike name stay out.
    assert {row["repo"] for row in doc["consumers"]} == {"payments-client"}
    # The README mention and the lockfile entry live in checkouts that do not
    # declare the package, so either one counting would show up here: both
    # are in scope and absent from both consumer lists.
    for decoy in ("docs-only", "lockfile-only"):
        assert decoy in doc["scope"]
        assert decoy not in {row["repo"] for row in doc["consumers"]}
        assert decoy not in {row["repo"] for row in doc["dev_consumers"]}


def test_development_declarations_stay_separate(shop):
    doc = find_package_consumers(shop(), "@shop/refunds")
    assert doc["dev_consumers"] == [
        {"repo": "tooling", "manifest": "package.json", "section": "devDependencies"}
    ]
    assert {row["repo"] for row in doc["consumers"]} | {
        row["repo"] for row in doc["dev_consumers"]
    } == {"payments-client", "tooling"}


def test_two_producers_are_reported_as_ambiguous(shop):
    doc = find_package_consumers(shop(extra_producer=True), "@shop/refunds")
    assert doc["ambiguous"] == ["sdk", "sdk-fork"]
    assert doc["producers"] == [
        {"repo": "sdk", "manifest": "package.json"},
        {"repo": "sdk-fork", "manifest": "package.json"},
    ]


def test_repo_selection_limits_the_lookup(shop):
    doc = find_package_consumers(shop(), "@shop/refunds", repos=["tooling"])
    assert doc["scope"] == ["tooling"]
    assert doc["consumers"] == []
    assert [row["repo"] for row in doc["dev_consumers"]] == ["tooling"]
    with pytest.raises(ValueError, match="Unknown repository id"):
        find_package_consumers(shop(), "@shop/refunds", repos=["missing"])


def test_unreadable_manifest_is_reported_without_failing(shop):
    doc = find_package_consumers(shop(broken=True), "@shop/refunds")
    assert [row["repo"] for row in doc["unreadable"]] == ["broken"]
    assert doc["unreadable"][0]["manifest"] == "package.json"
    assert [row["repo"] for row in doc["consumers"]] == ["payments-client"]


def test_lookup_never_runs_a_command(shop, monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("the package lookup must not execute anything")

    monkeypatch.setattr(subprocess, "run", _fail)
    monkeypatch.setattr(subprocess, "check_output", _fail)
    monkeypatch.setattr(subprocess, "Popen", _fail)
    doc = find_package_consumers(shop(), "@shop/refunds")
    assert [row["repo"] for row in doc["consumers"]] == ["payments-client"]


@pytest.mark.parametrize("name", ["", "  ", "@shop/refunds ", None, 7])
def test_invalid_package_names_are_rejected(shop, name):
    with pytest.raises(ValueError, match="Package name"):
        find_package_consumers(shop(), name)
