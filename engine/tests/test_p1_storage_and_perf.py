"""Regression tests for P1 storage GC, hardlink cloning, version selection, and host/diff performance."""
from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from repobrain_engine.hub import ask_pipeline, storage, versions
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.refresh_lifecycle import valid_artifact
from repobrain_engine.hub.storage import (
    GENERATION_SCHEMA_VERSION,
    atomic_write_json,
    atomic_write_text,
    create_generation,
    promote_generation,
    prune_generations,
    read_current_pointer,
    write_run_record,
)
from repobrain_engine.hub.working_context import (
    _extract_dirty_excluded_paths,
    collect_working_context,
)


def _git(workspace, *args: str) -> str:
    res = run_git(list(args), cwd=workspace)
    assert res.returncode == 0, res.stderr
    return res.stdout.strip()


def test_clone_generation_hardlinks_agent_docs_and_isolates_atomic_writes(tmp_path) -> None:
    gen1 = create_generation(tmp_path, "20260101T000000000001Z-aaa", clone_active=False)
    doc1 = gen1 / "agents" / "core.md"
    meta1 = gen1 / "snapshot.json"
    atomic_write_text(doc1, "# Original agent knowledge\n")
    atomic_write_json(meta1, {"head_sha": "a" * 40})

    gen2 = create_generation(tmp_path, "20260101T000000000002Z-bbb", clone_active=False, source_generation=gen1.name)
    doc2 = gen2 / "agents" / "core.md"
    meta2 = gen2 / "snapshot.json"

    # Immutable agent doc is hardlinked (same inode); mutable JSON metadata is copied.
    assert doc1.stat().st_ino == doc2.stat().st_ino
    assert meta1.stat().st_ino != meta2.stat().st_ino

    # Atomic write to gen2 replaces its inode without mutating gen1.
    atomic_write_text(doc2, "# Updated agent knowledge\n")
    assert doc1.read_text(encoding="utf-8") == "# Original agent knowledge\n"
    assert doc2.read_text(encoding="utf-8") == "# Updated agent knowledge\n"
    assert doc1.stat().st_ino != doc2.stat().st_ino


def test_prune_preserves_reactivated_generation_on_pointer_read_error(tmp_path, monkeypatch, caplog) -> None:
    monkeypatch.setenv("RB_KEEP_GENERATIONS", "2")
    older = create_generation(tmp_path, "20260101-older", clone_active=False)
    promote_generation(tmp_path, generation=older.name, head_sha="a" * 40, merkle_root="m1")
    newer = create_generation(tmp_path, "20260102-newer", clone_active=False)
    promote_generation(tmp_path, generation=newer.name, head_sha="b" * 40, merkle_root="m2")

    # Switching back to an older commit reactivates its saved generation.
    monkeypatch.setenv("RB_KEEP_GENERATIONS", "1")
    pointer = storage.control_root(tmp_path) / storage.CURRENT_FILENAME
    read_text = Path.read_text

    def fail_pointer_read(path, *args, **kwargs):
        if path == pointer:
            raise PermissionError("current.json unavailable")
        return read_text(path, *args, **kwargs)

    with patch.object(Path, "read_text", fail_pointer_read):
        promote_generation(tmp_path, generation=older.name, head_sha="a" * 40, merkle_root="m1")

    assert "Deferring generation pruning" in caplog.text
    assert older.is_dir() and newer.is_dir()
    assert read_current_pointer(tmp_path)["generation"] == older.name
    assert prune_generations(tmp_path) == [newer.name]
    assert older.is_dir() and not newer.exists()


@pytest.mark.parametrize(
    "pointer",
    [
        None,
        "{",
        '{"schema_version": 999, "generation": "123"}',
        '{"schema_version": 1, "generation": "missing"}',
        '{"schema_version": 1, "generation": " 123 "}',
        '{"schema_version": 1, "generation": 123}',
    ],
    ids=["absent", "malformed", "schema", "missing-target", "padded", "non-string"],
)
def test_invalid_pointer_defers_all_generation_cleanup(tmp_path, caplog, pointer) -> None:
    # The padded and numeric IDs would both resolve to a real directory if coerced.
    older = create_generation(tmp_path, "123", clone_active=False)
    newer = create_generation(tmp_path, "456", clone_active=False)
    for generation in (older, newer):
        atomic_write_json(generation / "published.json", {})
    tombstone = older.parent / ".pruning-stale"
    tombstone.mkdir()
    if pointer is not None:
        atomic_write_text(storage.control_root(tmp_path) / storage.CURRENT_FILENAME, pointer)

    assert read_current_pointer(tmp_path) is None
    with patch.object(storage, "_try_prune_generation") as prune:
        assert prune_generations(tmp_path, keep_published=1) == []
        prune.assert_not_called()
    assert "Deferring generation pruning" in caplog.text
    assert older.is_dir() and newer.is_dir() and tombstone.is_dir()


def test_pruning_skips_pointer_lookup_when_disabled_or_no_generations(tmp_path) -> None:
    with patch.object(storage, "read_current_pointer") as read:
        assert prune_generations(tmp_path, keep_published=1) == []
        create_generation(tmp_path, "candidate", clone_active=False)
        assert prune_generations(tmp_path, keep_published=0) == []
        read.assert_not_called()


def test_pruning_protects_active_generation_even_with_tombstone_prefix(tmp_path) -> None:
    active = create_generation(tmp_path, ".pruning-active", clone_active=False)
    stale = active.parent / ".pruning-stale"
    stale.mkdir()
    promote_generation(tmp_path, generation=active.name, head_sha="a" * 40, merkle_root="m")
    assert active.is_dir() and not stale.exists()


def test_prune_generations_enforces_limit_and_protects_active_and_resumable(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("RB_KEEP_GENERATIONS", "2")
    gens = []
    for idx in range(4):
        name = f"20260101T00000{idx}000000Z-{'a' * 12}"
        root = create_generation(tmp_path, name, clone_active=False)
        atomic_write_json(root / "snapshot.json", {"head_sha": f"{idx}" * 40})
        promote_generation(tmp_path, generation=name, head_sha=f"{idx}" * 40, merkle_root="m")
        gens.append(name)

    # Create one resumable candidate and one invalidated candidate.
    resumable = create_generation(tmp_path, "20260101T000009000000Z-res", clone_active=False)
    atomic_write_json(resumable / "resume.json", {"schema_version": 1, "mode": "full"})
    invalid = create_generation(tmp_path, "20260101T000008000000Z-inv", clone_active=False)
    atomic_write_json(invalid / "resume.json", {"schema_version": 1, "invalidated": True})

    removed = prune_generations(tmp_path)
    remaining = {p.name for p in (tmp_path / ".repobrain" / "generations").iterdir()}

    assert gens[3] in remaining  # active
    assert gens[2] in remaining  # 2nd newest published
    assert gens[0] not in remaining and gens[1] not in remaining
    assert resumable.name in remaining
    assert invalid.name not in remaining
    assert invalid.name in removed


def test_select_ask_generation_uses_single_rev_list_call(tmp_path, monkeypatch) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    shas = []
    for i in range(4):
        (tmp_path / "f.py").write_text(f"x = {i}\n", encoding="utf-8")
        _git(tmp_path, "add", "f.py")
        _git(tmp_path, "commit", "-qm", f"c{i}")
        shas.append(_git(tmp_path, "rev-parse", "HEAD"))

    pointers = [
        {"generation": f"gen-{i}", "head_sha": shas[i]}
        for i in (0, 1, 2)
    ]
    monkeypatch.setattr(versions, "_saved_pointers", lambda ws: pointers)
    monkeypatch.setattr(
        versions, "_usable", lambda ws, ptr, cfg, **kwargs: ptr["generation"] != "gen-2",
    )

    git_calls: list[list[str]] = []
    real_run_git = versions.run_git

    def spy_run_git(args, *, cwd, timeout=15.0):
        git_calls.append(list(args))
        return real_run_git(args, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(versions, "run_git", spy_run_git)

    chosen = versions.select_ask_generation(tmp_path, shas[3], {})
    # gen-2 was unhealthy, so gen-1 (next nearest ancestor) is chosen; only rev-list calls, zero merge-base.
    assert chosen is not None and chosen["generation"] == "gen-1"
    assert all(call[0] == "rev-list" for call in git_calls)
    assert not any(call[0] == "merge-base" for call in git_calls)


_ANCESTOR_HEADS = {
    "head": "a" * 40,
    "near": "b" * 40,
    "older": "c" * 40,
    "sibling": "d" * 40,
}


def _ancestor_scan_fixture(monkeypatch, *, cap, scan_lines, scan_returncode=0,
                           reachable=(), counts=None):
    """Return deterministic mocked Git responses for _ancestor_distances."""
    heads = _ANCESTOR_HEADS
    calls = []
    counts = counts or {"near": "1", "older": "7"}

    def fake_run_git(args, *, cwd, timeout=15.0):
        calls.append(list(args))
        if args[:2] == ["rev-list", f"--max-count={cap}"]:
            return SimpleNamespace(
                returncode=scan_returncode,
                stdout="".join(f"{sha}\n" for sha in scan_lines),
                stderr="",
            )
        if args[:2] == ["rev-list", "--count"]:
            saved_head = args[2].split("..", 1)[0]
            name = next(name for name, sha in heads.items() if sha == saved_head)
            return SimpleNamespace(returncode=0, stdout=f"{counts[name]}\n", stderr="")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return SimpleNamespace(returncode=0 if args[2] in reachable else 1, stdout="", stderr="")
        raise AssertionError(f"unexpected git call: {args}")

    monkeypatch.setattr(versions, "_ANCESTOR_SCAN_LIMIT", cap)
    monkeypatch.setattr(versions, "run_git", fake_run_git)
    candidates = {heads["near"], heads["older"], heads["sibling"]}
    return heads, candidates, calls


def test_ancestor_distances_complete_short_scan(tmp_path, monkeypatch) -> None:
    heads = _ANCESTOR_HEADS
    heads, candidates, calls = _ancestor_scan_fixture(
        monkeypatch, cap=4, scan_lines=[heads["head"], heads["near"], heads["older"]],
    )

    distances = versions._ancestor_distances(tmp_path, heads["head"], candidates)

    assert distances == {heads["near"]: 1, heads["older"]: 7}
    assert not any(call[0] == "merge-base" for call in calls)
    assert sorted(distances, key=distances.get) == [heads["near"], heads["older"]]


def test_ancestor_distances_exactly_capped_scan_checks_unresolved(tmp_path, monkeypatch) -> None:
    heads = _ANCESTOR_HEADS
    heads, candidates, calls = _ancestor_scan_fixture(
        monkeypatch, cap=2, scan_lines=[heads["head"], heads["near"]], reachable={heads["older"]},
    )

    distances = versions._ancestor_distances(tmp_path, heads["head"], candidates)

    assert distances == {heads["near"]: 1, heads["older"]: 7}
    merge_base_candidates = {
        call[2] for call in calls if call[:2] == ["merge-base", "--is-ancestor"]
    }
    assert merge_base_candidates == {heads["older"], heads["sibling"]}
    assert sorted(distances, key=distances.get) == [heads["near"], heads["older"]]


def test_ancestor_distances_failed_scan_checks_every_candidate(tmp_path, monkeypatch) -> None:
    heads = _ANCESTOR_HEADS
    heads, candidates, calls = _ancestor_scan_fixture(
        monkeypatch,
        cap=2,
        scan_lines=[],
        scan_returncode=128,
        reachable={heads["near"], heads["older"]},
    )

    distances = versions._ancestor_distances(tmp_path, heads["head"], candidates)

    assert distances == {heads["near"]: 1, heads["older"]: 7}
    merge_base_candidates = {
        call[2] for call in calls if call[:2] == ["merge-base", "--is-ancestor"]
    }
    assert merge_base_candidates == candidates
    assert sorted(distances, key=distances.get) == [heads["near"], heads["older"]]


def test_prune_generations_defers_in_use_generation(tmp_path, monkeypatch) -> None:
    from repobrain_engine.hub.storage import use_knowledge_root

    monkeypatch.setenv("RB_KEEP_GENERATIONS", "1")
    gen1 = create_generation(tmp_path, "20260101T000001000000Z-aaa", clone_active=False)
    atomic_write_json(gen1 / "snapshot.json", {"head_sha": "1" * 40})
    promote_generation(tmp_path, generation=gen1.name, head_sha="1" * 40, merkle_root="m1")

    gen2 = create_generation(tmp_path, "20260101T000002000000Z-bbb", clone_active=False)
    atomic_write_json(gen2 / "snapshot.json", {"head_sha": "2" * 40})

    with use_knowledge_root(gen1):
        with use_knowledge_root(gen1):
            promote_generation(tmp_path, generation=gen2.name, head_sha="2" * 40, merkle_root="m2")
            assert gen1.is_dir()
        # Still held by outer reader lease
        assert prune_generations(tmp_path) == []
        assert gen1.is_dir()

    # Once all readers release their leases, pruning removes gen1 cleanly.
    removed = prune_generations(tmp_path)
    assert gen1.name in removed
    assert not gen1.exists()
    assert not list((tmp_path / ".repobrain" / "generations").glob(".pruning-*"))


def test_working_context_excludes_lockfiles_from_diff(tmp_path) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "app.py").write_text("v = 1\n", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text('{"lock": 1}\n', encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    head = _git(tmp_path, "rev-parse", "HEAD")

    (tmp_path / "app.py").write_text("v = 2\n", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text('{"lock": "' + ("x" * 20000) + '"}\n', encoding="utf-8")

    ctx1 = collect_working_context(tmp_path, head, head)
    assert "v = 2" in ctx1.prompt
    assert "x" * 500 not in ctx1.prompt

    # Further edits to an already-dirty lockfile must change fingerprint even though prompt excludes it.
    (tmp_path / "package-lock.json").write_text('{"lock": "' + ("y" * 20000) + '"}\n', encoding="utf-8")
    ctx2 = collect_working_context(tmp_path, head, head)
    assert ctx2.prompt == ctx1.prompt
    assert ctx2.fingerprint != ctx1.fingerprint


@pytest.mark.parametrize("quote_path", ["true", "false"])
@pytest.mark.parametrize("directory", ["docs", "文档", "my docs", "a -> b", "文 -> 档"])
def test_working_context_fingerprint_sees_successive_lockfile_edits(
    tmp_path, directory: str, quote_path: str
) -> None:
    if os.name == "nt" and ">" in directory:
        pytest.skip("Windows does not allow '>' in a file name")
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "core.quotePath", quote_path)
    lockfile = tmp_path / directory / "yarn.lock"
    lockfile.parent.mkdir()
    lockfile.write_text("lock v1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    head = _git(tmp_path, "rev-parse", "HEAD")

    lockfile.write_text("lock v2\n", encoding="utf-8")
    ctx1 = collect_working_context(tmp_path, head, head)
    lockfile.write_text("lock v3\n", encoding="utf-8")
    ctx2 = collect_working_context(tmp_path, head, head)

    assert "lock v" not in ctx1.prompt + ctx2.prompt
    assert ctx2.prompt == ctx1.prompt
    assert ctx2.fingerprint != ctx1.fingerprint


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (" M docs/yarn.lock\n", ["docs/yarn.lock"]),
        (' M "\\346\\226\\207\\346\\241\\243/yarn.lock"\n', ["文档/yarn.lock"]),
        (' M "a\\"b\\\\c\\td/yarn.lock"\n', ['a"b\\c\td/yarn.lock']),
        ('R  "old \\346\\226\\207/yarn.lock" -> "new \\346\\226\\207/yarn.lock"\n', ["new 文/yarn.lock"]),
        ("R  old/yarn.lock -> docs/notes.md\n", []),
        ('?? "\\346\\226\\207/yarn.lock"\n', []),
    ],
)
def test_dirty_lockfile_paths_are_decoded(status: str, expected: list[str]) -> None:
    assert _extract_dirty_excluded_paths(status) == expected


def test_working_context_fingerprint_sees_edits_beyond_the_prompt_window(tmp_path) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "z.py").write_text("z = 1\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    head = _git(tmp_path, "rev-parse", "HEAD")

    # a.py's diff alone overflows the 9,000-char prompt window, so z.py's
    # diff never reaches the prompt.
    (tmp_path / "a.py").write_text("# filler line\n" * 2000, encoding="utf-8")
    (tmp_path / "z.py").write_text("z = 2\n", encoding="utf-8")
    ctx1 = collect_working_context(tmp_path, head, head)
    assert "z = 2" not in ctx1.prompt
    assert len(ctx1.prompt) < 14000

    (tmp_path / "z.py").write_text("z = 3\n", encoding="utf-8")
    ctx2 = collect_working_context(tmp_path, head, head)
    assert ctx2.prompt == ctx1.prompt
    assert ctx2.fingerprint != ctx1.fingerprint


def test_valid_artifact_checks_non_empty_and_full_utf8(tmp_path) -> None:
    empty = tmp_path / "empty.md"
    empty.write_text("", encoding="utf-8")
    spaces = tmp_path / "spaces.md"
    spaces.write_text("   \n\t\n", encoding="utf-8")
    valid = tmp_path / "ok.md"
    valid.write_text("# Knowledge\n" + ("a" * 10000), encoding="utf-8")
    bad_tail = tmp_path / "bad_tail.md"
    bad_tail.write_bytes(b"# Knowledge\n" + (b"a" * 5000) + b"\xff\xfe")
    assert valid_artifact(empty) is False
    assert valid_artifact(spaces) is False
    assert valid_artifact(valid) is True
    assert valid_artifact(bad_tail) is False


@pytest.mark.asyncio
async def test_single_agent_doc_skips_host_routing_call(tmp_path, monkeypatch) -> None:
    rb_dir = tmp_path / ".repobrain"
    (rb_dir / "agents").mkdir(parents=True)
    (rb_dir / "map.md").write_text("core: main module\n", encoding="utf-8")
    (rb_dir / "agents" / "core.md").write_text("# Core Knowledge\nImportant details.\n", encoding="utf-8")

    def unexpected_route(**kwargs):
        pytest.fail("Single-doc project must inline without a second host CLI cold start")

    monkeypatch.setattr("repobrain_engine.hub.host_runner.run_host_text_generation", unexpected_route)
    settings = SimpleNamespace(
        RB_HOST_RUNNER="generic",
        RB_HOST_MODEL="",
        RB_HOST_COMMAND="host {prompt_file}",
        RB_HOST_OUTPUT_MODE="file",
        RB_HOST_TIMEOUT_SECONDS=30,
    )
    context = await ask_pipeline._build_host_runner_agent_context(tmp_path, "How does core work?", settings)
    assert "Important details." in context


@pytest.mark.parametrize("bad_id", ["", ".", "..", "../escape", "..\\escape", "a/b", "a\\b"])
def test_read_current_pointer_rejects_invalid_generation_ids(tmp_path, bad_id: str) -> None:
    rb_dir = tmp_path / ".repobrain"
    (rb_dir / "generations").mkdir(parents=True)
    (rb_dir / "escape").mkdir(parents=True)
    atomic_write_json(
        rb_dir / "current.json",
        {
            "schema_version": GENERATION_SCHEMA_VERSION,
            "generation": bad_id,
            "head_sha": "a" * 40,
            "merkle_root": "m",
        },
    )
    assert read_current_pointer(tmp_path) is None


@pytest.mark.parametrize("bad_id", ["", ".", "..", "../escape", "..\\escape", "a/b", "a\\b", " padded "])
def test_promote_generation_rejects_invalid_generation_ids(tmp_path, bad_id: str) -> None:
    rb_dir = tmp_path / ".repobrain"
    (rb_dir / "generations").mkdir(parents=True)
    (rb_dir / "escape").mkdir(parents=True)
    with pytest.raises(ValueError, match="Invalid generation id"):
        promote_generation(tmp_path, generation=bad_id, head_sha="a" * 40, merkle_root="m")
    assert not (rb_dir / "published.json").exists()
    assert not (rb_dir / "escape" / "published.json").exists()


@pytest.mark.parametrize("bad_id", ["", ".", "..", "../escape", "..\\escape", "a/b", "a\\b"])
def test_write_run_record_rejects_invalid_run_ids(tmp_path, bad_id: str) -> None:
    with pytest.raises(ValueError, match="Invalid run id"):
        write_run_record(tmp_path, bad_id, {"status": "ok"})


@pytest.mark.parametrize("bad_id", ["", ".", "..", "../escape", "..\\escape", "a/b", "a\\b", " padded "])
def test_create_generation_rejects_invalid_ids(tmp_path, bad_id: str) -> None:
    with pytest.raises(ValueError, match="Invalid generation id"):
        create_generation(tmp_path, bad_id, clone_active=False)
    with pytest.raises(ValueError, match="Invalid source generation id"):
        create_generation(tmp_path, "valid-gen", clone_active=False, source_generation=bad_id)
