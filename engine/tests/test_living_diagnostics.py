"""Test advisory store integrity, freshness diagnostics and safe reads."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.pitfalls import diagnostics, files, similarity, store
from repobrain_engine.hub.storage import atomic_write_text

REPORT = {"title": "Avoid shell", "symptom": "Breaks quoting", "prevention_rule": "Use subprocess"}
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_diagnosis_is_read_only_and_recovers_other_lines(tmp_path):
    assert not lk.diagnose_living_knowledge(tmp_path)["store_present"]
    root = tmp_path / ".repobrain"
    assert not root.exists()
    lk.record_pitfall(tmp_path, **REPORT)
    path = root / "pitfalls.jsonl"
    valid = path.read_bytes()
    bad = b'{"title":\n\xff\n' + valid + valid + b'{"schema_version":42}\nnull\n'
    path.write_bytes(bad)
    atomic_write_text(root / "decisions.jsonl", '{"status": ["bad"]}\n{"decision":')
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["status"] == "error"
    files = report["files"]
    assert files[path.name]["valid_records"] == 1
    assert files[path.name]["schema_versions"] == [2, 42]
    assert [item["line"] for item in files[path.name]["errors"]] == [1, 2, 4, 5, 6]
    assert len(files["decisions.jsonl"]["errors"]) == 2
    for read in (lk.load_pitfalls, lk.load_decisions, lk.migrate_living_knowledge):
        with pytest.raises(lk.LivingKnowledgeError):
            read(tmp_path)
    with pytest.raises(lk.LivingKnowledgeError):
        lk.record_pitfall(tmp_path, **REPORT)
    with pytest.raises(lk.LivingKnowledgeError):
        lk.record_decision(tmp_path, decision="a", rationale="b")
    assert path.read_bytes() == bad and not (root / "backups").exists()


@pytest.mark.parametrize("char", ["*", "?", "x"])
def test_scope_length_checked_before_writing(tmp_path, char):
    scope = [char * (lk.MAX_GLOB_CHARS + 1)]
    with pytest.raises(lk.LivingKnowledgeError, match="scope entry exceeds"):
        lk.record_pitfall(tmp_path, **REPORT, scope=scope)
    with pytest.raises(lk.LivingKnowledgeError, match="scope entry exceeds"):
        lk.record_decision(tmp_path, decision="one", rationale="two", scope=scope)
    assert not (tmp_path / ".repobrain").exists()

    boundary = char * lk.MAX_GLOB_CHARS
    lk.record_pitfall(tmp_path, **REPORT, scope=boundary)
    assert lk.load_pitfalls(tmp_path)[0]["scope"] == [boundary]


def test_redaction_cannot_expand_scope_past_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_TOKEN", "abc9")
    scope = "*" * (lk.MAX_GLOB_CHARS - 4) + "abc9"
    with pytest.raises(lk.LivingKnowledgeError, match="scope entry exceeds"):
        lk.record_pitfall(tmp_path, **REPORT, scope=scope)
    assert not (tmp_path / ".repobrain").exists()


@pytest.mark.parametrize("filename", ["pitfalls.jsonl", "decisions.jsonl"])
def test_oversized_stored_scope_is_a_line_error(tmp_path, filename):
    if filename == "pitfalls.jsonl":
        lk.record_pitfall(tmp_path, **REPORT, scope="src/x.py")
    else:
        lk.record_decision(tmp_path, decision="one", rationale="two", scope="src/x.py")
    path = tmp_path / ".repobrain" / filename
    valid = path.read_text(encoding="utf-8")
    bad = {**json.loads(valid), "id": "bad", "scope": ["*" * (lk.MAX_GLOB_CHARS + 1)]}
    content = json.dumps(bad) + "\n" + valid
    atomic_write_text(path, content)

    report = lk.diagnose_living_knowledge(tmp_path)
    info = report["files"][filename]
    assert report["status"] == "error" and info["valid_records"] == 1
    error, = info["errors"]
    assert error["line"] == 1 and "scope entry exceeds" in error["message"]
    with pytest.raises(lk.LivingKnowledgeError, match=f"{filename}:1: scope entry exceeds"):
        lk.query_living_knowledge(tmp_path, paths=["src/x.py"])
    if filename == "pitfalls.jsonl":
        with pytest.raises(lk.LivingKnowledgeError, match="scope entry exceeds"):
            lk.record_pitfall(tmp_path, **REPORT, scope="src/x.py")
    assert path.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("char", ["*", "?"])
def test_oversized_query_globs_do_not_expand_or_abort_matches(tmp_path, char):
    lk.record_pitfall(tmp_path, **REPORT, scope="src/x.py")
    oversized = char * (lk.MAX_GLOB_CHARS + 1)
    assert not similarity._keys_overlap("src/x.py", oversized)
    assert not similarity._keys_overlap(oversized, "src/x.py")
    result = lk.query_living_knowledge(tmp_path, paths=[oversized])
    assert not result["pitfalls"] and result["warnings"]
    result = lk.query_living_knowledge(tmp_path, paths=[oversized, "src/x.py"])
    assert result["paths"] == ["src/x.py"]
    assert result["pitfalls"][0]["match_reasons"] == ["path:src/x.py"]


def test_health_categories_and_legacy_alignment(tmp_path):
    root = tmp_path / ".repobrain"
    atomic_write_text(root / "rules.md", "Use queues")
    atomic_write_text(tmp_path / "pay.py", "queue()")
    for _ in range(2):
        lk.record_pitfall(tmp_path, **REPORT, pitfall_id="one", now=NOW)
    lk.record_pitfall(tmp_path, **REPORT, pitfall_id="two", now=NOW)
    lk.record_decision(tmp_path, decision="expire", rationale="temporary", now=NOW,
                       expires_at="2025-01-01")
    lk.record_decision(tmp_path, decision="use queue", rationale="ordered", anchors=["pay.py"],
                       now=NOW, also_append_log_md=False)
    (tmp_path / "pay.py").unlink()
    report = lk.diagnose_living_knowledge(tmp_path, now=NOW + timedelta(days=90))
    assert report["status"] == "warning"
    assert report["freshness"] == {"active": 1, "advisory_reminder": 1, "expired": 1, "needs_review": 1}
    assert len(report["low_confidence"]) == len(report["decayed"]) == 4
    assert report["near_duplicates"][0]["ids"] == ["one", "two"]
    assert report["legacy"]["matched"] == 1 and report["legacy"]["rules_present"]
    assert len(report["legacy"]["structured_only"]) == 1


@pytest.mark.parametrize("key,value", [
    ("recurrence_count", False), ("status", []), ("updated_at", "yesterday"),
    ("schema_version", 2.5), ("schema_version", 0), ("anchors", {}),
    ("anchors", [None]), ("anchors", [{"file": "file.py", "sha256": "bad"}]),
    ("terms", 1), ("title", None),
])
def test_invalid_fields_are_visible_and_never_rewritten(tmp_path, key, value):
    lk.record_pitfall(tmp_path, **REPORT)
    path = tmp_path / ".repobrain/pitfalls.jsonl"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw[key] = value
    atomic_write_text(path, json.dumps(raw))
    assert lk.diagnose_living_knowledge(tmp_path)["status"] == "error"
    with pytest.raises(lk.LivingKnowledgeError, match=r"pitfalls.jsonl:1"):
        lk.record_pitfall(tmp_path, **REPORT)


def test_legacy_read_errors_and_invalid_store_paths(tmp_path):
    root = tmp_path / ".repobrain"
    (root / "decisions.jsonl").mkdir(parents=True)
    (root / "rules.md").write_bytes(b"\xff")
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["files"]["rules.md"]["errors"]
    assert report["files"]["decisions.jsonl"]["errors"]
    with pytest.raises(lk.LivingKnowledgeError):
        lk.load_decisions(tmp_path)


def test_glob_work_is_bounded(tmp_path):
    import subprocess
    import sys

    # Separate process so even a regression in glob matching has a hard deadline.
    program = r"""
from repobrain_engine.hub import living_knowledge as lk
assert not lk.glob_match("a/" * 25 + "y", "**/" * 12 + "x")
assert lk.glob_match("a/" * 25 + "x", "**/" * 12 + "x")
assert not lk.glob_match("a" * 80, "*a" * 30 + "b")
assert lk.glob_match("src/nested/x.py", "src/**/?.py")
assert not lk.glob_match("src/nested/x.py", "src/?.py")
"""
    subprocess.run([sys.executable, "-c", program, str(tmp_path)], check=True, timeout=5)


@pytest.mark.parametrize("name", ["pitfalls.jsonl", "decisions.jsonl",
                                  "rules.md", "decisions/log.md"])
@pytest.mark.parametrize("kind", ["oversized", "binary", "directory", "fifo"])
def test_unreadable_control_files_are_errors(tmp_path, monkeypatch, name, kind):
    import os

    path = tmp_path / ".repobrain" / name
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(files, "MAX_STORE_BYTES", 40)
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO unavailable")
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_bytes(b" " * 41 if kind == "oversized" else b"\x00\x01binary")
    report = lk.diagnose_living_knowledge(tmp_path)
    info = report["files"][name]
    assert report["status"] == "error" and info["present"]
    message = info["errors"][0]["message"]
    assert {"oversized": "MAX_STORE_BYTES", "binary": "NUL"}.get(kind, "regular file") in message
    with pytest.raises(lk.LivingKnowledgeError):
        lk.query_living_knowledge(tmp_path)


def test_diagnostics_limit_errors_pairs_and_duplicates(tmp_path, monkeypatch):
    for key in ("first", "second", "third"):
        lk.record_pitfall(tmp_path, **REPORT, pitfall_id=key)
    control = tmp_path / ".repobrain"
    atomic_write_text(control / "decisions.jsonl", "broken\n" * 20)
    monkeypatch.setattr(store, "MAX_DIAGNOSTIC_ERRORS", 3)
    monkeypatch.setattr(diagnostics, "MAX_DUPLICATE_PAIRS", 2)
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["status"] == "error"
    assert report["duplicate_checks_truncated"] and len(report["near_duplicates"]) == 2
    info = report["files"]["decisions.jsonl"]
    assert info["errors_truncated"] and len(info["errors"]) == 3


@pytest.mark.parametrize("secret", ["sk-live1234567890", "AIza1234567890", "current-token-value"])
def test_secret_ids_and_manually_authored_metadata(tmp_path, monkeypatch, secret):
    from types import SimpleNamespace

    from repobrain_engine.hub.context_evidence import EvidenceSet
    from repobrain_engine.hub.context_knowledge import collect_living_knowledge

    monkeypatch.setenv("TEST_TOKEN", "current-token-value")
    with pytest.raises(ValueError, match="secret") as pitfall:
        lk.record_pitfall(tmp_path, **REPORT, pitfall_id=secret)
    with pytest.raises(ValueError, match="secret") as decision:
        lk.record_decision(tmp_path, decision="one", rationale="two", decision_id=secret)
    assert secret not in str(pitfall.value) + str(decision.value)
    assert not (tmp_path / ".repobrain").exists()
    lk.record_pitfall(tmp_path, **REPORT, scope="app.py")
    path = tmp_path / ".repobrain/pitfalls.jsonl"
    row = json.loads(path.read_text(encoding="utf-8"))
    atomic_write_text(path, json.dumps({**row, "id": secret, "title": secret, "recurrence_count": 2}))
    context = collect_living_knowledge(
        {"app": SimpleNamespace(root=tmp_path)}, task="", anchors=[], terms=[],
        selected={("app", "app.py")}, project_root=tmp_path.parent, result=EvidenceSet(),
    )
    assert context["pitfalls"]
    for result in (lk.list_pitfalls(tmp_path), lk.query_living_knowledge(tmp_path), context):
        assert secret not in json.dumps(result)
        assert "<redacted>" in json.dumps(result)


def test_newly_active_secret_is_hidden_in_drift_and_embedded_metadata(tmp_path, monkeypatch):
    secret = "newly-private"
    path = tmp_path / f"{secret}.py"
    atomic_write_text(path, "bad")
    lk.record_pitfall(tmp_path, title=secret, symptom=secret, prevention_rule=secret,
                      pitfall_id=secret, anchors=[path.name])
    atomic_write_text(path, "bad()")
    monkeypatch.setenv("TEST_SECRET", secret)
    check = lk.load_pitfalls(tmp_path)
    assert check[0]["is_drifted"]
    assert secret not in json.dumps(check)
    assert secret not in json.dumps(lk.query_living_knowledge(tmp_path))
