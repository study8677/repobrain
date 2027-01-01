"""Forced interleavings for cancelled refresh work and graph writers."""
from __future__ import annotations

import asyncio
import json
import multiprocessing
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from repobrain_engine.hub import (
    refresh_artifacts,
    refresh_pipeline,
    retrieval_graph,
    scanner,
    storage,
)
from repobrain_engine.hub.contracts import RefreshStatus


@pytest.mark.asyncio
async def test_cancelled_insights_cannot_overwrite_a_retry(tmp_path, monkeypatch):
    """A1-09. Finish cancelled workers in seeded order after a successful retry."""
    root = storage.create_generation(tmp_path, "new", clone_active=False)
    rng = random.Random(109)
    blocked = [threading.Event() for _ in range(3)]
    started = [threading.Event() for _ in blocked]
    attempts = iter(range(len(blocked) + 1))

    def extract(workspace):
        i = next(attempts)
        if i == len(blocked):
            return "successful retry"
        started[i].set()
        assert blocked[i].wait(15)
        return f"cancelled {i}"

    def stage(i):
        status = RefreshStatus(refresh_run_id=str(i), overall_status="partial")
        return refresh_pipeline._FullRefresh(tmp_path, root, status, {}, False, host=True)

    monkeypatch.setattr(scanner, "extract_git_insights", extract)
    doc = root / "modules/_git_insights.md"
    with storage.use_knowledge_root(root):
        try:
            for i, event in enumerate(started):
                run = stage(i)
                task = asyncio.create_task(run.git_insights(asyncio.Semaphore(1)))
                assert await asyncio.to_thread(event.wait, 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert run.status.stages["git_insights"] == "failed"
                assert not doc.exists()
            retry = stage(3)
            await retry.git_insights(asyncio.Semaphore(1))
            assert retry.status.stages["git_insights"] == "success"
            assert "successful retry" in doc.read_text()
        finally:
            rng.shuffle(blocked)
            for event in blocked:
                event.set()
            # Drain the actual executor, including any post-extraction writes.
            await asyncio.get_running_loop().shutdown_default_executor()
    assert "successful retry" in doc.read_text()
    assert "cancelled" not in doc.read_text()
    assert json.loads((root / "status.json").read_text())["stages"]["git_insights"] == "success"


def _append(workspace, key):
    retrieval_graph._append_knowledge_graph_store(workspace, {
        "retrieval_id": str(key), "tool_name": "tool", "raw_output": f"result-{key}",
        "nodes": [{"id": str(key)}], "edges": [{"from": str(key), "to": str(key)}],
    })


def _check(workspace):
    graph = storage.knowledge_root(workspace) / "graph"

    def rows(name):
        with (graph / name).open(encoding="utf-8") as stream:
            return [json.loads(line)["retrieval_id"] for line in stream]

    ids = rows("nodes.jsonl")
    assert rows("edges.jsonl") == ids
    assert f"retrieval_id: {ids[-1]}\n" in (graph / "latest_graph_context.md").read_text()
    return ids


def test_concurrent_trim_serializes_through_latest_context(tmp_path, monkeypatch):
    """A1-10. Stop one writer during replacement while the next enters the lock."""
    monkeypatch.setenv("RB_GRAPH_STORE_MAX_ROWS", "4")
    for i in range(1, 5):
        _append(tmp_path, i)
    monkeypatch.setenv("RB_GRAPH_STORE_MAX_ROWS", "2")
    writing = threading.Event()
    waiting = threading.Event()
    lock = storage.graph_store_lock

    @contextmanager
    def observe(root):
        if writing.is_set():
            waiting.set()
        with lock(root):
            yield

    def pause(path, content):
        if path.name == "nodes.jsonl" and not writing.is_set():
            writing.set()
            assert waiting.wait(10)
        storage.atomic_write_text(path, content)

    monkeypatch.setattr(retrieval_graph, "graph_store_lock", observe)
    monkeypatch.setattr(retrieval_graph, "atomic_write_text", pause)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_append, tmp_path, 5)
        assert writing.wait(10)
        second = pool.submit(_append, tmp_path, 6)
        first.result(timeout=10)
        second.result(timeout=10)
    assert _check(tmp_path) == ["5", "6"]


def _process_writer(workspace, batch, barrier):
    for key in batch:
        barrier.wait(timeout=20)
        _append(workspace, key)


def test_graph_process_writers_retain_the_last_round(tmp_path, monkeypatch):
    """A1-10. A barrier between rounds gives a deterministic set of newest IDs."""
    rng = random.Random(110)
    width = 3
    batches = [rng.sample(range(i * 1000, (i + 1) * 1000), 8) for i in range(width)]
    monkeypatch.setenv("RB_GRAPH_STORE_MAX_ROWS", str(width))
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(width)
    processes = [
        ctx.Process(target=_process_writer, args=(tmp_path, batch, barrier)) for batch in batches
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=30)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()
    assert set(_check(tmp_path)) == {str(batch[-1]) for batch in batches}


def test_mixed_retrieval_sizes_and_export_keep_matching_ids(tmp_path, monkeypatch):
    rng = random.Random(1100)
    monkeypatch.setenv("RB_RETRIEVAL_MODE", "full")
    monkeypatch.setenv("RB_RETRIEVAL_ARTIFACT_MAX_FILES", "3")
    for i in range(12):
        limit = rng.randrange(2, 15)
        monkeypatch.setenv("RB_GRAPH_STORE_MAX_ROWS", str(limit))
        retrieval_graph.record_retrieval_graph(
            tmp_path, f"tool{i}", {str(j): "item" for j in range(rng.randrange(6))}, f"result {i}",
        )
        graph = storage.knowledge_root(tmp_path) / "graph"
        ids = []
        for name in ("nodes.jsonl", "edges.jsonl"):
            rows = [json.loads(line) for line in (graph / name).read_text().splitlines()]
            assert 1 <= len(rows) <= limit
            ids.append({row["retrieval_id"] for row in rows})
            assert rows[-1]["tool_name"] == f"tool{i}"
        assert ids[0] == ids[1]
    refresh_artifacts._export_normalized_graph_store(graph.parent, {
        "nodes": [{"id": "A"}], "edges": [{"from": "A", "to": "A"}],
    })
    assert "tool11" in (graph / "edges.jsonl").read_text()
    assert len(list((graph.parent / "retrieval_graphs").glob("*.json"))) == 3
