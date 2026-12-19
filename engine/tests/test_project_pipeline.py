"""Real checkouts for project boundary, isolated refresh and read-only status."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading

import pytest

from repobrain_engine import _cli_entry
from repobrain_engine.hub import project_pipeline
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.project_pipeline import project_status, refresh_project
from repobrain_engine.hub.project_scope import resolve_scope, validate_checkout
from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    knowledge_root,
    read_current_pointer,
    refresh_lock,
)


def _manifest(path: Path, *roots: tuple[str, str]) -> Path:
    atomic_write_json(
        path,
        {
            "project": "sample",
            "members": [{"id": key, "root": value} for key, value in roots],
        },
    )
    return path


def test_single_facts_request_cannot_silently_launch_neighbor_models(tmp_path, commit_workspace, monkeypatch):
    from repobrain_engine.hub import project_pipeline

    parent = tmp_path / "workspace"
    _repo(parent, commit_workspace)
    _repo(parent / "component", commit_workspace)
    manifest = _manifest(parent / ".repobrain/project.json", ("child", "component"))
    calls = []

    def record(name, path, **kwargs):
        calls.append((name, path))
        return {"id": name, "status": "success"}

    monkeypatch.setattr(project_pipeline, "_refresh_member", record)
    refresh_project(parent, facts=True)
    assert calls == [("workspace", parent)]
    refresh_project(parent, facts=True, project=str(manifest))
    assert calls[-1] == ("child", parent / "component")


@pytest.mark.parametrize(
    ("bad", "field", "reason"),
    [
        ("private sentinel", "", "must be an object"),
        ({"id": "bad alias", "root": "worker"}, ".id", "Invalid repository id"),
        ({"id": "worker"}, ".root", "requires a non-empty 'root'"),
        ({"id": "api", "root": "worker"}, ".id", "Duplicate repository id: api"),
        ({"id": "worker", "root": "./api"}, ".root", "Duplicate Git checkout"),
    ],
)
def test_manifest_member_error_has_location(tmp_path, bad, field, reason):
    manifest = tmp_path / "project.json"
    atomic_write_json(
        manifest,
        {
            "project": "sample",
            "members": [
                {"id": "ui", "root": "web"},
                {"id": "api", "root": "api"},
                bad,
            ],
        },
    )
    with pytest.raises(ValueError) as exc:
        resolve_scope(tmp_path, project=str(manifest))
    message = str(exc.value)
    assert message.startswith(f"members[2]{field}: ")
    assert reason in message
    assert "private sentinel" not in message
    assert "bad alias" not in message
    assert str(tmp_path) not in message


def _repo(path: Path, commit_workspace) -> str:
    atomic_write_text(path / "src" / "main.py", f"def main(): return {path.name!r}\n")
    return commit_workspace(path)


def test_documented_shop_manifest_resolves_relative_checkouts(tmp_path, commit_workspace):
    example = Path(__file__).resolve().parents[2] / "docs" / "examples" / "shop.json"
    root = tmp_path / "shop"
    web, api = root / "web", root / "api"
    _repo(web, commit_workspace)
    _repo(api, commit_workspace)
    manifest = root / "shop.json"
    manifest.write_bytes(example.read_bytes())
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()

    assert resolve_scope(unrelated, project=str(manifest)) == {"web": web, "api": api}


def test_scope_discovery_and_filtering(tmp_path, commit_workspace):
    root = tmp_path / "web"
    _repo(root, commit_workspace)
    assert resolve_scope(root / "src") == {"web": root}
    with pytest.raises(ValueError, match="checkout root"):
        resolve_scope(root / "src", discover=False)
    _manifest(tmp_path / ".repobrain/project.json", ("ui", "web"), ("api", "missing"))
    assert resolve_scope(tmp_path) == {"ui": root, "api": tmp_path / "missing"}
    assert resolve_scope(tmp_path, repos=["api"]) == {"api": tmp_path / "missing"}
    with pytest.raises(ValueError, match="Git checkout"):
        resolve_scope(tmp_path, discover=False)
    with pytest.raises(ValueError, match="Unknown"):
        resolve_scope(tmp_path, repos=["other"])
    with pytest.raises(ValueError, match="Duplicate"):
        resolve_scope(tmp_path, repos=["ui", "ui"])
    with pytest.raises(ValueError, match="positive"):
        refresh_project(tmp_path, jobs=0)


@pytest.mark.parametrize(
    "members",
    [
        (),
        (("a", "."), ("a", "other")),
        (("a", "."), ("b", "./sub/..")),
        (("bad:id", "."),),
        (("empty", ""),),
        (("..", "a"),),
    ],
)
def test_invalid_scope_rejected(tmp_path, members):
    manifest = _manifest(tmp_path / "members.json", *members)
    with pytest.raises(ValueError):
        resolve_scope(tmp_path, project=str(manifest))


def test_external_member_requires_explicit_scope(tmp_path, commit_workspace):
    workspace = tmp_path / "workspace"
    sibling = tmp_path / "external"
    _repo(sibling, commit_workspace)
    manifest = _manifest(
        workspace / ".repobrain/project.json", ("external", "../external")
    )
    with pytest.raises(ValueError, match="outside"):
        resolve_scope(workspace)
    assert resolve_scope(workspace, project=str(manifest)) == {"external": sibling}
    with pytest.raises(ValueError, match="checkout root"):
        validate_checkout(sibling / "src")


def test_distinct_linked_worktrees_preserve_independent_indexes(
    tmp_path, commit_workspace
):
    base, linked = tmp_path / "base", tmp_path / "worktree"
    _repo(base, commit_workspace)
    run_git(
        ["worktree", "add", "--detach", str(linked), "HEAD"], cwd=base
    ).check_returncode()
    manifest = _manifest(
        tmp_path / "scope.json", ("base", "base"), ("linked", "worktree")
    )
    assert resolve_scope(tmp_path, str(manifest)) == {"base": base, "linked": linked}
    report = refresh_project(
        tmp_path, project=str(manifest), repos=["linked"], scan_only=True
    )
    assert not report["partial"], report
    assert report["repos"][0]["state"] == "indexed"
    assert read_current_pointer(linked) is not None
    assert not (base / ".repobrain").exists()


@pytest.mark.skipif(os.name == "nt", reason="symlink privileges vary on Windows")
def test_symlink_escape_and_redirected_storage_are_rejected(tmp_path, commit_workspace):
    workspace = tmp_path / "workspace"
    checkout = tmp_path / "external"
    _repo(checkout, commit_workspace)
    _manifest(workspace / ".repobrain/project.json", ("outside", "linked"))
    (workspace / "linked").symlink_to(checkout, target_is_directory=True)
    with pytest.raises(ValueError, match="outside"):
        resolve_scope(workspace)
    (checkout / ".repobrain").symlink_to(workspace, target_is_directory=True)
    with pytest.raises(ValueError, match="redirected"):
        validate_checkout(checkout)


def test_parallel_scan_isolated_and_fails_per_member(
    tmp_path, commit_workspace, monkeypatch
):
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path / "unrelated"))
    monkeypatch.delenv("RB_REFRESH_SCAN_ONLY", raising=False)
    a, b = tmp_path / "a", tmp_path / "b"
    heads = [_repo(root, commit_workspace) for root in (a, b)]
    manifest = _manifest(
        tmp_path / "sample.json", ("one", "a"), ("two", "b"), ("three", "c")
    )
    options = {"project": str(manifest)}
    initial = project_status(tmp_path, **options)
    assert initial["partial"]
    assert [item["state"] for item in initial["repos"]] == [
        "unindexed",
        "unindexed",
        "unavailable",
    ]
    assert not (a / ".repobrain").exists()

    result = refresh_project(tmp_path, scan_only=True, **options)
    assert result["partial"]
    assert [item["id"] for item in result["repos"]] == ["one", "two", "three"]
    first, second, missing = result["repos"]
    assert missing["status"] == "failed"
    for head, item in zip(heads, [first, second]):
        assert item["status"] == "success", item
        assert item["head"] == item["knowledge_head"] == head
        assert item["mode"] == "full"
        assert item["state"] == "indexed" and item["scan_only"]
        assert item["token_usage"]["requests"] == 0
    assert not (tmp_path / "c").exists()
    assert not (tmp_path / "unrelated").exists()
    assert "RB_REFRESH_SCAN_ONLY" not in os.environ
    assert os.environ["WORKSPACE_PATH"] == str(tmp_path / "unrelated")

    old = read_current_pointer(a)
    atomic_write_text(a / "src/main.py", "def main(): return 'edited'\n")
    result = refresh_project(tmp_path, repos=["one", "two"], scan_only=True, **options)
    assert result["partial"]
    failed, ok = result["repos"]
    assert failed["status"] == "failed" and failed["dirty"]
    assert read_current_pointer(a) == old
    assert ok["mode"] == "noop" and ok["status"] == "success"
    run_git(["commit", "-am", "change"], cwd=a).check_returncode()
    row = project_status(tmp_path, repos=["one"], **options)["repos"][0]
    assert row["state"] == "stale" and row["head"] != row["knowledge_head"]


def test_each_member_uses_own_env_and_does_not_recurse(
    tmp_path, commit_workspace, monkeypatch
):
    monkeypatch.delenv("RB_REFRESH_SCAN_ONLY", raising=False)
    a, b = tmp_path / "a", tmp_path / "b"
    for checkout, value in ((a, "1"), (b, "invalid-bool")):
        atomic_write_text(checkout / ".env", f"RB_REFRESH_SCAN_ONLY={value}\n")
        _repo(checkout, commit_workspace)
    _manifest(tmp_path / ".repobrain/project.json", ("a", "a"), ("b", "b"))
    _manifest(a / ".repobrain/project.json", ("nested", "../b"))
    result = refresh_project(tmp_path)
    assert result["partial"]
    success, failed = result["repos"]
    assert success["status"] == "success" and success["scan_only"], result
    assert failed["status"] == "failed" and "RB_REFRESH_SCAN_ONLY" in failed["error"]
    assert read_current_pointer(b) is None


def test_scan_only_cannot_displace_complete_knowledge_or_bypass_lock(
    tmp_path, commit_workspace
):
    _repo(tmp_path, commit_workspace)
    with refresh_lock(tmp_path):
        result = refresh_project(tmp_path, scan_only=True)
        assert result["partial"] and "active" in result["repos"][0]["error"]
    assert read_current_pointer(tmp_path) is None
    assert not refresh_project(tmp_path, scan_only=True)["partial"]
    old = read_current_pointer(tmp_path)
    # Even a damaged generation marked model-backed requires explicit repair.
    atomic_write_json(
        knowledge_root(tmp_path) / "refresh_config.json", {"scan_only": False}
    )
    result = refresh_project(tmp_path, full=True, scan_only=True)
    assert result["partial"]
    assert "Refusing scan-only" in result["repos"][0]["error"]
    assert read_current_pointer(tmp_path) == old


def test_project_status_uses_bounded_concurrency_and_preserves_manifest_order(
    tmp_path, monkeypatch
):
    names = [f"r{i}" for i in range(6)]
    manifest = _manifest(tmp_path / "project.json", *((name, name) for name in names))
    barrier = threading.Barrier(4, timeout=5)
    release_held = threading.Event()
    lock = threading.Lock()
    started = 0
    active = 0
    peak = 0
    held_key: str | None = None
    finished: list[str] = []

    def stub_status(key: str, path: Path) -> dict:
        nonlocal started, active, peak, held_key
        with lock:
            started += 1
            order = started
            active += 1
            peak = max(peak, active)
            if order <= 4 and held_key is None and key != names[-1]:
                held_key = key
        try:
            if order <= 4:
                barrier.wait()
            if key == held_key:
                assert release_held.wait(timeout=5)
            if key == "r2":
                return {
                    "id": key,
                    "status": "failed",
                    "state": "unavailable",
                    "error": "missing checkout",
                }
            return {
                "id": key,
                "status": "success",
                "head": f"head-{key}",
                "dirty": False,
                "state": "unindexed",
                "knowledge_head": None,
                "scan_only": None,
            }
        finally:
            with lock:
                active -= 1
                finished.append(key)
                if len(finished) == len(names) - 1:
                    release_held.set()

    monkeypatch.setattr(project_pipeline, "_status", stub_status)
    report = project_status(tmp_path, project=str(manifest))

    assert peak == 4
    assert held_key is not None
    assert finished[-1] == held_key
    assert finished != names
    assert report["partial"] is True
    assert [row["id"] for row in report["repos"]] == names
    assert [row["status"] for row in report["repos"]] == [
        "success",
        "success",
        "failed",
        "success",
        "success",
        "success",
    ]
    assert report["repos"][2]["state"] == "unavailable"


def test_status_cli_returns_partial_json_and_exits_3_on_missing_repo(
    tmp_path, commit_workspace, capsys
):
    a, b = tmp_path / "a", tmp_path / "b"
    _repo(a, commit_workspace)
    _repo(b, commit_workspace)
    manifest = _manifest(
        tmp_path / "project.json",
        ("first", "a"),
        ("missing", "absent"),
        ("last", "b"),
    )

    with pytest.raises(SystemExit) as exc:
        _cli_entry.refresh_main(
            ["--status", "--workspace", str(tmp_path), "--project", str(manifest)]
        )

    assert exc.value.code == 3
    payload = json.loads(capsys.readouterr().out)
    assert payload["partial"] is True
    assert [row["id"] for row in payload["repos"]] == ["first", "missing", "last"]
    assert [row["status"] for row in payload["repos"]] == [
        "success",
        "failed",
        "success",
    ]
    assert [row["state"] for row in payload["repos"]] == [
        "unindexed",
        "unavailable",
        "unindexed",
    ]


def test_partial_status_then_scoped_read_only_retry(tmp_path, commit_workspace, capsys):
    _repo(tmp_path / "web", commit_workspace)
    manifest = _manifest(
        tmp_path / "shop.json", ("web", "web"), ("worker", "worker")
    )
    before = manifest.read_bytes()
    with pytest.raises(SystemExit) as exc:
        _cli_entry.refresh_main(["--status", "--project", str(manifest)])
    assert exc.value.code == 3
    original = json.loads(capsys.readouterr().out)
    assert original["partial"]
    assert [row["id"] for row in original["repos"]
            if row["state"] == "unavailable"] == ["worker"]
    _repo(tmp_path / "worker", commit_workspace)
    try:
        _cli_entry.refresh_main(
            ["--status", "--project", str(manifest), "--repo", "worker"]
        )
    except SystemExit as exc:
        assert exc.code == 0
    retry = json.loads(capsys.readouterr().out)
    assert not retry["partial"]
    assert [row["id"] for row in retry["repos"]] == ["worker"]
    assert original["partial"]
    assert manifest.read_bytes() == before
    assert not any((tmp_path / name / ".repobrain").exists()
                   for name in ("web", "worker"))
