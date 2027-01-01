"""Fault injection for incremental recovery, publication and leased readers."""
from __future__ import annotations

import hashlib
import json
import os
import random
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from types import SimpleNamespace

import pytest
from repobrain_engine.config import reset_settings
from repobrain_engine.hub import (
    ask_pipeline,
    context_index,
    incremental,
    incremental_artifacts,
    refresh_lifecycle,
    storage,
    versions,
)
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.ask_documents import DocumentInventory
from repobrain_engine.hub.contracts import (
    ChangeRecord,
    ImpactCandidate,
    ImpactDecision,
    ImpactPlan,
    ImpactVerification,
    RefreshStatus,
)
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


@pytest.fixture
def repo(tmp_path, commit_workspace, monkeypatch):
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("RB_CONTEXT_FACTS", "0")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    reset_settings()
    atomic_write_text(tmp_path / "app/main.py", "answer = 1\n")
    head = commit_workspace(tmp_path)
    _publish(tmp_path, "old", head)
    yield tmp_path
    reset_settings()


def _status(head):
    return RefreshStatus(refresh_run_id="test", overall_status="success", head_sha=head)


def _prepare(repo, name, head):
    root = storage.create_generation(repo, name, clone_active=False)
    refresh_lifecycle.save_recovery(
        root, mode="full", target_head=head, baseline_generation=None,
        config=refresh_lifecycle.generation_config(),
    )
    snapshot = incremental.build_workspace_snapshot(repo, head)
    incremental.save_snapshot(root, snapshot)
    atomic_write_text(root / "map.md", "# Map " + name)
    atomic_write_text(root / "agents/app.md", "# " + name)
    return root, snapshot


def _publish(repo, name, head):
    root, snapshot = _prepare(repo, name, head)
    refresh_lifecycle.publish_candidate(
        repo, root, snapshot, _status(head), refresh_lifecycle.generation_config(),
    )
    return root


def _change(repo):
    atomic_write_text(repo / "app/main.py", "answer = 2\n")
    run_git(["commit", "-qam", "changed"], cwd=repo).check_returncode()
    return versions.workspace_head(repo)


@pytest.mark.asyncio
async def test_inconsistent_plan_cannot_publish_inherited_analysis(repo):
    """A1-01. Exercise discovery and direct resume independently for every mutation."""
    pointer = storage.read_current_pointer(repo)
    target = _change(repo)
    root = storage.create_generation(repo, "new", clone_active=True)
    snapshot = incremental.build_workspace_snapshot(repo, target)
    incremental.save_snapshot(root, snapshot)
    key, = snapshot["groups"]
    decision = ImpactDecision(group_id=key, decision="affected", reason="changed source")
    payload = ImpactPlan(
        run_id="change", baseline_generation="old", baseline_head=pointer["head_sha"],
        target_head=target, round=1, changes=[ChangeRecord(path="app/main.py", change_type="modified")],
        candidates=[ImpactCandidate(**snapshot["groups"][key])], decisions=[decision],
        verifier=ImpactVerification(decisions=[decision], approved=True),
        affected_group_ids=[key], artifacts=["map", "agent_docs", "knowledge_graph"],
    ).model_dump(mode="json")
    plan_file = root / "impact_plan.json"
    atomic_write_json(plan_file, payload)
    options = {"target_head": target, "baseline_generation": "old", "config": refresh_lifecycle.generation_config()}
    refresh_lifecycle.save_recovery(root, mode="incremental", **options)
    journal = root / "execution.json"
    atomic_write_json(journal, {"group_states": {key: {"state": "failed"}}})
    find = refresh_lifecycle.find_recovery
    assert find(repo, **options) == (root, "incremental")

    async def rejected():
        assert find(repo, **options) is None
        with pytest.raises(incremental.IncrementalRefreshError, match="recovery"):
            await incremental._resume_failed_generation(repo, generation_root=root, model=object())
        assert storage.read_current_pointer(repo) == pointer
        assert not (root / "published.json").exists()
        assert (root / "agents/app.md").read_text() == "# old"

    for field in payload:
        damaged = deepcopy(payload)
        del damaged[field]
        with pytest.raises(ValueError):
            ImpactPlan.from_persisted(damaged)
        atomic_write_json(plan_file, damaged)
        await rejected()

    rng = random.Random(101)
    for field in [*payload, *(rng.choice(list(payload)) for _ in range(24))]:
        damaged = deepcopy(payload)
        damaged[field] = rng.choice([None, False, "other", {"x": 0}, [key, key]])
        atomic_write_json(plan_file, damaged)
        await rejected()

    for patch in (
        {"affected_group_ids": []}, {"affected_group_ids": [key, key]},
        {"unaffected_group_ids": [key]}, {"decisions": []}, {"unresolved_group_ids": [key]},
        {"decisions": payload["decisions"] * 2}, {"round": "1"},
        {"verifier": dict(payload["verifier"], approved=False)},
    ):
        with pytest.raises(ValueError):
            ImpactPlan.from_persisted({**payload, **patch})
    atomic_write_json(plan_file, payload)
    for states in ([], {"unknown": {"state": "failed"}}, {key: None}, {key: {"state": "skipped"}}):
        atomic_write_json(journal, {"group_states": states})
        await rejected()
    journal.unlink()
    assert find(repo, **options) == (root, "incremental")
    for changes in ({"groups": {}}, {"file_to_group": {}}, {"group_hashes": {key: "changed"}}):
        incremental.save_snapshot(root, {**snapshot, **changes})
        await rejected()

    # Even a newly checkpointed but inconsistent set must fail validation.
    incremental.save_snapshot(root, snapshot)
    for patch in (
        {"affected_group_ids": [], "decisions": [], "candidates": []},
        {"candidates": [dict(payload["candidates"][0], files=["wrong.py"])]},
        {"affected_group_ids": ["unknown"], "candidates": [],
         "decisions": [dict(payload["decisions"][0], group_id="unknown")]},
    ):
        atomic_write_json(plan_file, {**payload, **patch})
        refresh_lifecycle.save_recovery(root, mode="incremental", **options)
        await rejected()


class Interrupted(BaseException):
    """Simulate a stop that cannot run the ordinary failure handler."""


@pytest.mark.parametrize("failure", [Interrupted, PermissionError])
@pytest.mark.parametrize("boundary", ["current.json", "published.json", ".last_refresh_sha"])
@pytest.mark.parametrize("after", [False, True])
def test_publication_fault_boundaries(repo, monkeypatch, boundary, after, failure):
    """A1-02. All selectors must agree on the single pointer switch."""
    old = versions.workspace_head(repo)
    target = _change(repo)
    root, snapshot = _prepare(repo, "new", target)
    config = refresh_lifecycle.generation_config()
    control = storage.control_root(repo)
    fail_at = (root if boundary == "published.json" else control) / boundary
    replace = os.replace

    def interrupt(source, destination):
        if destination != fail_at:
            return replace(source, destination)
        if after:
            replace(source, destination)
        raise failure("publication interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt)
        with pytest.raises(failure):
            refresh_lifecycle.publish_candidate(repo, root, snapshot, _status(target), config)

    committed = boundary != "current.json" or after
    expected = "new" if committed else "old"
    assert storage.read_current_pointer(repo)["generation"] == expected
    if not committed:
        assert not (root / "published.json").exists()
        # Recreate the erroneous old receipt with an outstanding journal.
        atomic_write_json(root / "published.json", {"schema_version": 1, "generation": "new", "head_sha": target})
    for pointer in (
        versions.context_pointer(repo, target),
        versions.select_ask_generation(repo, target, config),
        versions.select_refresh_baseline(repo, target, config),
    ):
        assert pointer["generation"] == expected
    assert context_index._background(repo, target)[0]["head_sha"] == (target if committed else old)
    storage.prune_generations(repo, keep_published=1)
    assert storage.knowledge_root(repo).name == expected
    assert storage.knowledge_root(repo).is_dir()
    if committed:
        _publish(repo, "next", target)
        assert not (root / "resume.json").exists()
        assert root.name in {p["generation"] for p in versions._saved_pointers(repo)}


def test_unpublished_clones_and_failed_receipts_never_displace_history(repo):
    head = versions.workspace_head(repo)
    rng = random.Random(102)
    for i in range(12):
        root = storage.create_generation(repo, f"staging{i}", clone_active=True)
        assert versions.find_exact_generation(repo, head, refresh_lifecycle.generation_config())["generation"] == "old"
        if rng.getrandbits(1):
            (root / "resume.json").unlink()
            atomic_write_json(root / "status.json", {"overall_status": rng.choice(["partial", "failed"])})
        if rng.getrandbits(1):
            atomic_write_json(root / "published.json", {"schema_version": 1, "generation": root.name, "head_sha": head})
    assert [p["generation"] for p in versions._saved_pointers(repo)] == ["old"]


@pytest.mark.asyncio
async def test_ask_reselects_after_pruning_and_holds_lease_through_context(repo, monkeypatch):
    """A1-08. Force pruning both before and after acquiring the read lease."""
    monkeypatch.setenv("RB_KEEP_GENERATIONS", "1")
    head = versions.workspace_head(repo)
    old = storage.knowledge_root(repo)
    select = versions.select_ask_generation
    collect = ask_pipeline.collect_working_context
    barrier = Barrier(2, timeout=10)
    selected = []

    def promote():
        barrier.wait()
        _publish(repo, "replacement", head)
        barrier.wait()

    def choose(*args, **kwargs):
        pointer = select(*args, **kwargs)
        selected.append(pointer["generation"])
        if len(selected) == 1:
            barrier.wait()
            barrier.wait()
            assert not old.exists()
        return pointer

    def context(*args):
        pinned = storage.knowledge_root(repo)
        if pinned.name == "replacement":
            for name in random.Random(108).sample(range(10), 3):
                _publish(repo, f"concurrent{name}", head)
                assert pinned.is_dir()
        return collect(*args)

    async def answer(workspace, question):
        inventory = DocumentInventory.collect(workspace)
        assert inventory.root.name == "replacement"
        assert list(inventory.paths) == ["app.md"]
        assert "Map replacement" in inventory.routing_map
        return "complete"

    monkeypatch.setattr(versions, "select_ask_generation", choose)
    monkeypatch.setattr(ask_pipeline, "collect_working_context", context)
    monkeypatch.setattr(ask_pipeline, "_ask_selected_generation", answer)
    with ThreadPoolExecutor(1) as pool:
        writer = pool.submit(promote)
        assert await ask_pipeline.ask_pipeline(repo, "test") == "complete"
        writer.result()
    assert selected == ["old", "replacement"]
    with pytest.raises(FileNotFoundError), storage.use_knowledge_root(old):
        pytest.fail("installed missing generation")


@pytest.mark.asyncio
async def test_incremental_checkpoints_hash_saved_bytes(tmp_path, monkeypatch):
    """A1-15. Vary newline conventions, whitespace and Unicode payloads."""
    from agents import Runner

    monkeypatch.setenv("RB_CONTEXT_FACTS", "0")
    reset_settings()
    rng = random.Random(115)
    samples = ["Heading\r\nDetail", "标题\né \r\nbody \t", "a\rb\nc\r\nd"]
    for _ in range(12):
        samples.append("😀" + "".join(rng.choices(["\n", "\r", "\r\n", "テスト ", "\t"], k=14)) + "z")
    calls = []

    async def run(*args, **kwargs):
        calls.append(sample)
        return SimpleNamespace(final_output=sample)

    monkeypatch.setattr(Runner, "run", run)
    monkeypatch.setattr(incremental_artifacts, "_entry_lookup", lambda *a: {"g": ("app", object(), object())})
    snapshot = {"groups": {"g": {"module": "app", "artifact_path": "agents/app.md"}}}
    for i, sample in enumerate(samples):
        root = tmp_path / str(i)
        doc = root / "agents/app.md"
        with storage.use_knowledge_root(root):
            async def execute():
                await incremental_artifacts.execute_affected_groups(
                    tmp_path, snapshot, ["g"], object(), _status("head"),
                )

            calls.clear()
            await execute()
            await execute()
            assert calls == [sample]
            state = json.loads((root / "execution.json").read_text())["group_states"]["g"]
            assert state["digest"] == hashlib.sha256(doc.read_bytes()).hexdigest()
            assert doc.read_bytes() == sample.strip().encode()
            doc.write_bytes(doc.read_bytes() + b" ")
            await execute()
            assert len(calls) == 2
    reset_settings()
