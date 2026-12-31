import json
from pathlib import Path

import pytest
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.storage import atomic_write_text


def legacy_stores(root):
    lk.record_pitfall(root, title="Shell", symptom="Breaks quoting", prevention_rule="Avoid shell")
    lk.record_decision(root, decision="Local", rationale="Offline")
    control = root / ".repobrain"
    for name in ("pitfalls.jsonl", "decisions.jsonl", "guardrails.json"):
        path = control / name
        data = json.loads(path.read_text(encoding="utf-8"))
        data["schema_version"] = 1
        data["extension"] = "保留"
        if name == "pitfalls.jsonl":
            del data["schema_version"], data["last_seen_at"]
        if name == "decisions.jsonl":
            del data["recurrence_count"]
        atomic_write_text(path, json.dumps(data) + "\r\n", newline="")
    return control


def snapshot(root):
    return {p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def test_migration_repairs_both_copies_of_overlong_generated_id(tmp_path):
    lk.record_pitfall(tmp_path, title="Retired API", symptom="Bad result", prevention_rule="Use v2",
                      pitfall_id="short", forbidden_regex="old_api")
    control = tmp_path / ".repobrain"
    pid = "a" * 128
    old_id = "guardrail-" + pid
    names = {lk.PITFALLS_FILENAME, lk.GUARDRAILS_FILENAME}
    for name in names:
        path = control / name
        atomic_write_text(path, path.read_text(encoding="utf-8").replace("short", pid))
    before = snapshot(control)
    pitfall, = lk.load_pitfalls(tmp_path)
    rule, = lk.load_guardrails(tmp_path)
    assert rule == pitfall["guardrail"] and rule["pitfall_id"] == pid
    assert len(rule["id"]) <= 128 and rule["id"] in rule["ci_check_snippet"]
    assert lk.diagnose_living_knowledge(tmp_path)["migration_needed"]
    preview = lk.migrate_living_knowledge(tmp_path, dry_run=True)
    assert set(preview["changes"]) == names and snapshot(control) == before
    done = lk.migrate_living_knowledge(tmp_path)
    assert done["changes"] == preview["changes"]
    for name in names:
        backup, = (control / "backups").glob(f"{name}.*.bak")
        assert backup.read_bytes() == before[Path(name)][0]
        assert old_id not in (control / name).read_text(encoding="utf-8")
    assert lk.load_guardrails(tmp_path) == [lk.load_pitfalls(tmp_path)[0]["guardrail"]] == [rule]
    assert lk.migrate_living_knowledge(tmp_path)["files_changed"] == 0


def test_migration_does_not_shorten_invalid_manual_ids(tmp_path):
    pid = "a" * 119
    rule = {"id": "guardrail-" + pid, "pitfall_id": pid, "source": "manual", "forbidden_regex": "old_api"}
    control = tmp_path / ".repobrain"
    atomic_write_text(control / lk.GUARDRAILS_FILENAME, json.dumps({"schema_version": 2, "guardrails": [rule]}))
    before = snapshot(control)
    for read in (lk.load_guardrails, lk.migrate_living_knowledge):
        with pytest.raises(lk.LivingKnowledgeError, match="guardrail id"):
            read(tmp_path)
    assert snapshot(control) == before


def test_migration_snapshots_only_changed_stores(tmp_path):
    control = legacy_stores(tmp_path)
    path = control / "pitfalls.jsonl"
    pitfall = lk.load_pitfalls(tmp_path, verify=False)[0]
    assert pitfall["schema_version"] == 2 and pitfall["last_seen_at"] == pitfall["updated_at"]
    assert lk.load_decisions(tmp_path)[0]["recurrence_count"] == 1
    current = json.dumps({**pitfall, "id": "current"})
    atomic_write_text(path, current + "\n\n" + path.read_bytes().decode(), newline="")
    before = snapshot(control)
    preview = lk.migrate_living_knowledge(tmp_path, dry_run=True)
    assert snapshot(control) == before
    assert preview["files_changed"] == 3 and preview["backups"] == []
    assert preview["changes"]["pitfalls.jsonl"]["lines"] == [3]
    done = lk.migrate_living_knowledge(tmp_path)
    assert done["changes"] == preview["changes"]
    assert len(done["backups"]) == 3
    for name in done["changes"]:
        backup, = (control / "backups").glob(f"{name}.*.bak")
        assert backup.read_bytes() == before[Path(name)][0]
        content = (control / name).read_text(encoding="utf-8")
        upgraded = json.loads(content.splitlines()[-1] if name.endswith(".jsonl") else content)
        assert upgraded["extension"] == "保留" and upgraded["schema_version"] == 2
    assert path.read_text(encoding="utf-8").startswith(current + "\n\n")
    assert len(lk.load_pitfalls(tmp_path)) == 2
    after = snapshot(control)
    assert lk.migrate_living_knowledge(tmp_path)["changes"] == {}
    assert snapshot(control) == after


@pytest.mark.parametrize(("filename", "load"), [
    ("pitfalls.jsonl", lk.load_pitfalls),
    ("decisions.jsonl", lk.load_decisions),
    ("guardrails.json", lk.load_guardrails),
])
def test_future_schema_blocks_reads_writes_and_entire_migration(tmp_path, filename, load):
    control = legacy_stores(tmp_path)
    atomic_write_text(control / filename, '{"schema_version":99}\n')
    before = snapshot(control)
    with pytest.raises(lk.LivingKnowledgeError, match="schema_version 99.*Upgrade"):
        load(tmp_path)
    with pytest.raises(lk.LivingKnowledgeError, match="schema_version"):
        lk.migrate_living_knowledge(tmp_path)
    with pytest.raises(lk.LivingKnowledgeError, match="schema_version"):
        if filename == "decisions.jsonl":
            lk.record_decision(tmp_path, decision="one", rationale="two")
        else:
            lk.record_pitfall(tmp_path, title="one", symptom="two", prevention_rule="three")
    assert snapshot(control) == before


def test_failed_backup_does_not_replace_any_sources(tmp_path, monkeypatch):
    control = legacy_stores(tmp_path)
    before = snapshot(control)

    def fail_on_second(path, *args, **kwargs):
        if path.name.startswith("decisions"):
            raise OSError("disk full")
        atomic_write_text(path, *args, **kwargs)

    monkeypatch.setattr(lk, "atomic_write_text", fail_on_second)
    with pytest.raises(OSError, match="disk full"):
        lk.migrate_living_knowledge(tmp_path)
    assert all(snapshot(control)[name] == info for name, info in before.items())


def test_ordinary_write_also_backs_up_only_affected_legacy_files(tmp_path):
    control = legacy_stores(tmp_path)
    before = snapshot(control)
    args = {"title": "Shell", "symptom": "Breaks quoting", "prevention_rule": "Avoid shell"}
    lk.record_pitfall(tmp_path, **args, dry_run=True)
    assert before == snapshot(control)
    lk.record_pitfall(tmp_path, **args)
    assert len(list((control / "backups").glob("*.bak"))) == 2
    report = lk.migrate_living_knowledge(tmp_path, dry_run=True)
    assert set(report["changes"]) == {"decisions.jsonl"}


@pytest.mark.parametrize("content", [None, '{"schema_version":2,"guardrails":[]}',
                                     '{"schema_version":99}', '{bad'])
def test_migration_without_a_lock_has_no_preflight_side_effects(tmp_path, content):
    root = tmp_path / "checkout"
    with pytest.raises(FileNotFoundError):
        lk.migrate_living_knowledge(root)
    assert not root.exists()
    root.mkdir()
    if content:
        atomic_write_text(root / ".repobrain/guardrails.json", content)
    before = snapshot(root)
    for preview in (True, False):
        if content and "guardrails" not in content:
            with pytest.raises(lk.LivingKnowledgeError):
                lk.migrate_living_knowledge(root, dry_run=preview)
        else:
            assert lk.migrate_living_knowledge(root, dry_run=preview)["files_changed"] == 0
        assert snapshot(root) == before
        assert (root / ".repobrain").exists() == bool(content)


@pytest.mark.parametrize("name", [
    "", "rules.md", "pitfalls.jsonl", "decisions.jsonl", "guardrails.json",
    "decisions", "decisions/log.md", "living_knowledge.lock", "backups",
])
def test_control_symlinks_never_read_or_replace_external_files(tmp_path, name):
    from repobrain_engine.hub.context_knowledge import (
        living_knowledge_fingerprint_parts,
    )

    root = tmp_path / "checkout"
    control = root / ".repobrain"
    outside = tmp_path / "outside"
    outside.mkdir()
    link = control / name
    link.parent.mkdir(parents=True)
    is_dir = name in ("", "decisions", "backups")
    target = outside if is_dir else outside / "private"
    if name != lk.LOCK_FILENAME:
        atomic_write_text(outside / "private", "outside contents")
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege required")
        raise
    before = snapshot(outside)
    if name == "backups":
        atomic_write_text(control / "guardrails.json", '{"schema_version":1,"guardrails":[]}')
    if name not in ("decisions", "decisions/log.md", "rules.md"):
        with pytest.raises(lk.LivingKnowledgeError, match="symlink"):
            lk.migrate_living_knowledge(root)
    if name != "backups":
        for reader in (lk.query_living_knowledge, lambda ws: living_knowledge_fingerprint_parts([ws])):
            with pytest.raises(lk.LivingKnowledgeError, match="symlink"):
                reader(root)
        if name in ("", lk.LOCK_FILENAME):
            with pytest.raises(lk.LivingKnowledgeError, match="symlink"):
                lk.diagnose_living_knowledge(root)
        else:
            report = lk.diagnose_living_knowledge(root)
            assert report["status"] == "error" and "symlink" in json.dumps(report)
    if name != "rules.md":
        with pytest.raises(lk.LivingKnowledgeError, match="symlink"):
            if name.startswith("decisions"):
                lk.record_decision(root, decision="a", rationale="b")
            else:
                lk.record_pitfall(root, title="a", symptom="b", prevention_rule="c")
    assert snapshot(outside) == before
    assert link.is_symlink()


@pytest.mark.parametrize("failure", ["different_anchor", "sharing_violation"])
def test_concurrent_first_writers_do_not_resolve_busy_lock_file(tmp_path, monkeypatch, failure):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    root = tmp_path.resolve()
    lock = root / ".repobrain" / lk.LOCK_FILENAME
    resolve = Path.resolve
    start = Barrier(4)

    def resolve_during_creation(path, *args, **kwargs):
        if path == lock:
            # Windows realpath can retain the extended path prefix if a file
            # changes between its two final-path lookups.
            if failure == "different_anchor":
                return root.parent / "other-anchor" / lock.name
            raise PermissionError("sharing violation")
        return resolve(path, *args, **kwargs)

    def acquire(_):
        start.wait(timeout=5)
        with lk._store_lock(root) as locked:
            return locked

    monkeypatch.setattr(Path, "resolve", resolve_during_creation)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(acquire, range(4))) == [True] * 4
    with lk._store_lock(root, read_only=True) as locked:
        assert locked


@pytest.mark.parametrize("reader", ["query", "diagnose", "check", "preview"])
def test_first_writer_during_lockless_snapshot(tmp_path, monkeypatch, reader):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    control = legacy_stores(tmp_path)
    (control / lk.LOCK_FILENAME).unlink()
    first_read = Event()
    writer_done = Event()
    original = lk._read_store
    reads = []
    main = get_ident()

    def pause_after_pitfalls(root, name, **kwargs):
        store = original(root, name, **kwargs)
        if get_ident() == main and name == lk.PITFALLS_FILENAME:
            reads.append(store)
            first_read.set()
            assert writer_done.wait(5)
        return store

    def first_writer():
        assert first_read.wait(5)
        try:
            if reader == "preview":
                lk.migrate_living_knowledge(tmp_path)
            else:
                lk.record_pitfall(tmp_path, title="New", symptom="Crash", prevention_rule="Avoid",
                                  forbidden_regex="bad")
        finally:
            writer_done.set()

    monkeypatch.setattr(lk, "_read_store", pause_after_pitfalls)
    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(first_writer)
        result = {"query": lk.query_living_knowledge, "diagnose": lk.diagnose_living_knowledge,
                  "check": lk.check_guardrails,
                  "preview": lambda ws: lk.migrate_living_knowledge(ws, dry_run=True)}[reader](tmp_path)
        writer.result(timeout=5)
    assert len(reads) == 2
    if reader == "query":
        assert result["guardrails"][0]["pitfall_status"] == "graduated_to_guardrail"
    elif reader == "diagnose":
        assert result["freshness"]["graduated"] == 1 and result["status"] != "error"
    elif reader == "check":
        assert result["checked_guardrails"] == 1 and result["status"] == "uncovered_zero_files"
        assert len(result["warnings"]) == 1 and "no files matched" in result["warnings"][0]
    else:
        assert result["files_changed"] == 0


@pytest.mark.parametrize("writer", ["pitfall", "decision", "migration"])
def test_snapshot_readers_wait_for_both_replacements(tmp_path, monkeypatch, writer):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    legacy_stores(tmp_path)
    original = lk.atomic_write_text
    paused, release = Event(), Event()

    def pause_after_first_write(path, *args, **kwargs):
        original(path, *args, **kwargs)
        if path.name in (lk.PITFALLS_FILENAME, lk.DECISIONS_FILENAME) and not paused.is_set():
            paused.set()
            assert release.wait(5)

    monkeypatch.setattr(lk, "atomic_write_text", pause_after_first_write)
    operations = {
        "pitfall": lambda: lk.record_pitfall(tmp_path, title="Shell", symptom="Breaks quoting",
                                            prevention_rule="Avoid shell", forbidden_regex="sh"),
        "decision": lambda: lk.record_decision(tmp_path, decision="Use queues", rationale="FIFO"),
        "migration": lambda: lk.migrate_living_knowledge(tmp_path),
    }
    with ThreadPoolExecutor(max_workers=3) as pool:
        change = pool.submit(operations[writer])
        assert paused.wait(5)
        report = pool.submit(lk.diagnose_living_knowledge, tmp_path)
        query = pool.submit(lk.query_living_knowledge, tmp_path)
        try:
            for future in (report, query):
                with pytest.raises(TimeoutError):
                    future.result(timeout=0.1)
        finally:
            release.set()
        change.result(timeout=5)
        diagnosis, result = report.result(timeout=5), query.result(timeout=5)
    assert diagnosis["status"] != "error"
    assert not diagnosis["legacy"]["structured_only"]
    if writer == "migration":
        assert not diagnosis["migration_needed"]
    if writer == "pitfall":
        assert result["guardrails"][0]["pitfall_status"] == "graduated_to_guardrail"
    if writer == "decision":
        assert diagnosis["legacy"]["matched"] == len(result["decisions"]) == 2
