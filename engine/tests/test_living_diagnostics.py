import json
from datetime import datetime, timedelta, timezone

import pytest

from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


REPORT = dict(title="Avoid shell", symptom="Breaks quoting", prevention_rule="Use subprocess")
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
    atomic_write_text(root / "guardrails.json", '{\n  "guardrails": [')
    atomic_write_text(root / "decisions.jsonl", '{"status": ["bad"]}\n{"decision":')
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["status"] == "error"
    files = report["files"]
    assert files[path.name]["valid_records"] == 1
    assert files[path.name]["schema_versions"] == [2, 42]
    assert [item["line"] for item in files[path.name]["errors"]] == [1, 2, 4, 5, 6]
    assert files["guardrails.json"]["errors"][0]["line"] == 2
    assert len(files["decisions.jsonl"]["errors"]) == 2
    for read in (lk.load_pitfalls, lk.load_decisions, lk.load_guardrails, lk.migrate_living_knowledge):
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
    assert not lk._keys_overlap("src/x.py", oversized)
    assert not lk._keys_overlap(oversized, "src/x.py")
    result = lk.query_living_knowledge(tmp_path, paths=[oversized])
    assert not result["pitfalls"] and result["warnings"]
    result = lk.query_living_knowledge(tmp_path, paths=[oversized, "src/x.py"])
    assert result["paths"] == ["src/x.py"]
    assert result["pitfalls"][0]["match_reasons"] == ["path:src/x.py"]


@pytest.mark.parametrize("field", ["scope_glob", "exclude_glob"])
def test_oversized_stored_guardrail_glob_does_not_abort_diagnostics(tmp_path, field):
    atomic_write_json(tmp_path / ".repobrain/guardrails.json", {"schema_version": 2, "guardrails": [
        {"id": "bad", field: ["*" * (lk.MAX_GLOB_CHARS + 1)]},
        {"id": "valid", "forbidden_regex": "shell"},
    ]})
    report = lk.diagnose_living_knowledge(tmp_path)
    error, = report["files"]["guardrails.json"]["errors"]
    assert f"{field} entry exceeds" in error["message"]
    assert report["guardrail_regex_checks"] == [{"id": "valid", "warning": None}]
    with pytest.raises(lk.LivingKnowledgeError, match=f"{field} entry exceeds"):
        lk.check_guardrails(tmp_path)


def test_health_categories_and_legacy_alignment(tmp_path):
    root = tmp_path / ".repobrain"
    atomic_write_text(root / "rules.md", "Use queues")
    atomic_write_text(tmp_path / "pay.py", "queue()")
    lk.record_pitfall(tmp_path, **REPORT, pitfall_id="one", now=NOW, forbidden_regex="shell")
    lk.record_pitfall(tmp_path, **REPORT, pitfall_id="two", now=NOW)
    lk.record_decision(tmp_path, decision="expire", rationale="temporary", now=NOW,
                       expires_at="2025-01-01")
    lk.record_decision(tmp_path, decision="use queue", rationale="ordered", anchors=["pay.py"],
                       now=NOW, also_append_log_md=False)
    (tmp_path / "pay.py").unlink()
    report = lk.diagnose_living_knowledge(tmp_path, now=NOW + timedelta(days=90))
    assert report["status"] == "warning"
    assert report["freshness"] == dict(active=1, graduated=1, expired=1, needs_review=1)
    assert len(report["low_confidence"]) == len(report["decayed"]) == 4
    assert report["near_duplicates"][0]["ids"] == ["one", "two"]
    assert report["legacy"]["matched"] == 1 and report["legacy"]["rules_present"]
    assert len(report["legacy"]["structured_only"]) == 1
    assert report["guardrail_regex_checks"] == [{"id": "guardrail-one", "warning": None}]


def test_regex_diagnostics_continue_after_invalid_patterns(tmp_path):
    root = tmp_path / ".repobrain"
    atomic_write_json(root / "guardrails.json", {"schema_version": 1, "guardrails": [
        {"id": "broken", "forbidden_regex": "["}, {"id": "nested", "forbidden_regex": "(a+)+$"},
        {"id": "empty", "forbidden_regex": ".*"}, {"id": "missing"},
        {"id": "missing"}, {"id": "bad-source", "source": []},
    ]})
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["migration_needed"]
    assert len(report["files"]["guardrails.json"]["errors"]) == 3
    checks = report["guardrail_regex_checks"]
    assert [item["id"] for item in checks if item["warning"]] == ["nested", "empty", "missing"]
    with pytest.raises(lk.LivingKnowledgeError, match="forbidden_regex"):
        lk.check_guardrails(tmp_path)


@pytest.mark.parametrize("key,value", [
    ("recurrence_count", False), ("status", []), ("updated_at", "yesterday"),
    ("schema_version", 2.5), ("schema_version", 0), ("anchors", {}),
    ("anchors", [None]), ("anchors", [{"file": "file.py", "sha256": "bad"}]),
    ("terms", 1), ("guardrail", {"id": "bad", "case_sensitive": "true"}),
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


def test_guardrail_sync_warnings_and_scan_limits(tmp_path, monkeypatch):
    active = lk.record_pitfall(tmp_path, **REPORT, pitfall_id="active")
    rule = lk.record_pitfall(tmp_path, **REPORT, pitfall_id="rule", forbidden_regex="bad")
    other = lk.record_pitfall(tmp_path, **REPORT, pitfall_id="other", forbidden_regex="other")
    root = tmp_path / ".repobrain"
    atomic_write_json(root / "guardrails.json", {"schema_version": 2, "guardrails": [
        {**rule["guardrail"], "forbidden_regex": "wrong"},
        {"id": "pending", "pitfall_id": active["id"], "forbidden_regex": "pending"},
        {"id": "orphan", "pitfall_id": "deleted", "forbidden_regex": "lost"},
        {"id": "unset"},
    ]})
    stored = lk.load_pitfalls(tmp_path, verify=False)
    stored[-1]["guardrail"] = None
    assert stored[-1]["id"] == other["id"]
    atomic_write_text(root / "pitfalls.jsonl", "".join(json.dumps(p) + "\n" for p in stored))
    atomic_write_text(tmp_path / "app.py", "bad")
    atomic_write_text(tmp_path / "huge.py", "bad" * 100)
    monkeypatch.setattr(lk, "MAX_SCAN_BYTES", 10)
    result = lk.check_guardrails(tmp_path, target_paths=[".", ".repobrain/pitfalls.jsonl"])
    assert [v["file"] for v in result["violations"]] == ["app.py"]
    messages = "\n".join(result["warnings"])
    for part in ("no guardrail spec", "out of sync", "not graduated", "not found",
                 "no forbidden_regex", "MAX_SCAN_BYTES"):
        assert part in messages


@pytest.mark.parametrize("content", [
    b"[]", b'{"schema_version":2,"guardrails":{}}', b"\xff",
    b'{"schema_version":2,"guardrails":[{"id":"g","schema_version":3}]}',
    b'{"schema_version":2,"guardrails":[{"id":"g","scope_glob":["../bad"]}]}',
    b'{"schema_version":2,"guardrails":[{"id":"g","forbidden_regex":1}]}',
    b'{"schema_version":2,"guardrails":[{"id":"g","ci_check_snippet":false}]}',
    b'{"schema_version":2,"guardrails":[false]}',
    b'{"schema_version":2,"guardrails":[],"invalid":NaN}',
])
def test_invalid_guardrail_store_prevents_partial_pitfall_write(tmp_path, content):
    root = tmp_path / ".repobrain"
    root.mkdir()
    (root / "guardrails.json").write_bytes(content)
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["files"]["guardrails.json"]["errors"]
    with pytest.raises(lk.LivingKnowledgeError):
        lk.record_pitfall(tmp_path, **REPORT)
    assert not (root / "pitfalls.jsonl").exists()
    assert (root / "guardrails.json").read_bytes() == content


def test_legacy_read_errors_and_invalid_store_paths(tmp_path):
    root = tmp_path / ".repobrain"
    (root / "decisions.jsonl").mkdir(parents=True)
    (root / "rules.md").write_bytes(b"\xff")
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["files"]["rules.md"]["errors"]
    assert report["files"]["decisions.jsonl"]["errors"]
    with pytest.raises(lk.LivingKnowledgeError):
        lk.load_decisions(tmp_path)


def test_glob_and_regex_work_is_bounded(tmp_path):
    import subprocess
    import sys

    # Separate process so even a regression in native regex code has a hard deadline.
    program = r"""
from pathlib import Path
import sys
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text

root = Path(sys.argv[1])
assert not lk.glob_match("a/" * 25 + "y", "**/" * 12 + "x")
assert lk.glob_match("a/" * 25 + "x", "**/" * 12 + "x")
assert not lk.glob_match("a" * 80, "*a" * 30 + "b")
assert lk.glob_match("src/nested/x.py", "src/**/?.py")
assert not lk.glob_match("src/nested/x.py", "src/?.py")
atomic_write_text(root / "app.py", "a" * 10000 + "!")
for pattern in (r"((a+))+$", r"(a+){1,50}$", r"a+a+a+a+a+a+b", r"(a|aa)+$",
                r"(\(a+\))+$", r"(a+)\1"):
    atomic_write_json(root / ".repobrain/guardrails.json", {
        "schema_version": 2, "guardrails": [{"id": "unsafe", "forbidden_regex": pattern}],
    })
    report = lk.diagnose_living_knowledge(root)
    assert report["guardrail_regex_checks"][0]["warning"], pattern
    try:
        lk.check_guardrails(root)
    except lk.LivingKnowledgeError as exc:
        assert "Unsafe forbidden_regex" in str(exc)
    else:
        raise AssertionError(pattern)
"""
    subprocess.run([sys.executable, "-c", program, str(tmp_path)], check=True, timeout=5)


@pytest.mark.parametrize("pattern,case_sensitive,warning", [
    (r"(?:a?){50}a{50}$", True, True),
    (r"(a|A)+$", False, True),
    (r"(ab|AB)+$", False, True),
    (r"(a|A)+$", True, False),
    (r"(?i:a|A)+$", True, True),
    (r"(?-i:a|A)+$", False, False),
    (r"(a|b)+$", False, False),
])
def test_regex_lint_optional_repeats_and_case_overlap(tmp_path, pattern, case_sensitive, warning):
    lk.record_pitfall(tmp_path, **REPORT, forbidden_regex=pattern, case_sensitive=case_sensitive)
    check, = lk.diagnose_living_knowledge(tmp_path)["guardrail_regex_checks"]
    assert bool(check["warning"]) == warning


@pytest.mark.parametrize("field", ["scope_glob", "exclude_glob"])
def test_invalid_guardrail_glob_redacts_secrets(tmp_path, field):
    secret = "sk-live1234567890"
    with pytest.raises(ValueError, match="workspace-relative") as exc:
        lk.record_pitfall(tmp_path, **REPORT, **{field: [f"../{secret}"]})
    assert secret not in str(exc.value)
    assert not lk.load_pitfalls(tmp_path)


def test_regex_execution_deadline_and_pattern_limits(tmp_path, monkeypatch):
    for args in ({"forbidden_regex": "x" * (lk.MAX_PATTERN_CHARS + 1)},
                 {"scope_glob": "*" * (lk.MAX_GLOB_CHARS + 1)}):
        with pytest.raises(ValueError, match="exceeds"):
            lk.record_pitfall(tmp_path, **REPORT, **args)
    assert not lk.load_pitfalls(tmp_path)
    lk.record_pitfall(tmp_path, **REPORT, forbidden_regex="bad")
    atomic_write_text(tmp_path / "app.py", "bad")
    monkeypatch.setattr(lk, "REGEX_TIMEOUT_SECONDS", 0)
    with pytest.raises(lk.LivingKnowledgeError, match="timed out"):
        lk.check_guardrails(tmp_path)


@pytest.mark.parametrize("name", ["pitfalls.jsonl", "guardrails.json", "decisions.jsonl",
                                  "rules.md", "decisions/log.md"])
@pytest.mark.parametrize("kind", ["oversized", "binary", "directory", "fifo"])
def test_unreadable_control_files_are_errors(tmp_path, monkeypatch, name, kind):
    import os

    path = tmp_path / ".repobrain" / name
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(lk, "MAX_STORE_BYTES", 40)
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


def test_diagnostics_limit_errors_pairs_and_report_desync(tmp_path, monkeypatch):
    for key in ("first", "second", "third"):
        lk.record_pitfall(tmp_path, **REPORT, pitfall_id=key, forbidden_regex="shell")
    control = tmp_path / ".repobrain"
    specs = lk.load_guardrails(tmp_path)
    specs[0].update(forbidden_regex=".*", pitfall_id="deleted")
    atomic_write_json(control / "guardrails.json", {"schema_version": 2, "guardrails": specs})
    atomic_write_text(control / "decisions.jsonl", "broken\n" * 20)
    monkeypatch.setattr(lk, "MAX_DIAGNOSTIC_ERRORS", 3)
    monkeypatch.setattr(lk, "MAX_DUPLICATE_PAIRS", 2)
    report = lk.diagnose_living_knowledge(tmp_path)
    assert report["status"] == "error"
    assert report["duplicate_checks_truncated"] and len(report["near_duplicates"]) == 2
    info = report["files"]["decisions.jsonl"]
    assert info["errors_truncated"] and len(info["errors"]) == 3
    problems = str(report["files"]["guardrails.json"]["errors"])
    assert "out of sync" in problems and "not found" in problems
    assert report["guardrail_regex_checks"] == [{"id": spec["id"], "warning": None} for spec in specs]


@pytest.mark.parametrize("secret", ["sk-live1234567890", "AIza1234567890", "current-token-value"])
def test_secret_ids_and_manually_authored_metadata(tmp_path, monkeypatch, secret):
    from types import SimpleNamespace
    from repobrain_engine.hub.context_evidence import EvidenceSet
    from repobrain_engine.hub.context_knowledge import collect_living_knowledge

    monkeypatch.setenv("TEST_TOKEN", "current-token-value")
    with pytest.raises(ValueError, match="secret") as pitfall:
        lk.record_pitfall(tmp_path, **REPORT, pitfall_id=secret, forbidden_regex="bad")
    with pytest.raises(ValueError, match="secret") as decision:
        lk.record_decision(tmp_path, decision="one", rationale="two", decision_id=secret)
    assert secret not in str(pitfall.value) + str(decision.value)
    assert not (tmp_path / ".repobrain").exists()
    atomic_write_json(tmp_path / ".repobrain/guardrails.json", {"schema_version": 2, "guardrails": [
        dict(id=secret, pitfall_id=secret, title=secret, message=secret, forbidden_regex=secret,
             exclude_glob=[secret], ci_check_snippet=secret),
    ]})
    atomic_write_text(tmp_path / "app.py", secret)
    check = lk.check_guardrails(tmp_path)
    assert check["violations"] and check["warnings"]
    context = collect_living_knowledge(
        {"app": SimpleNamespace(root=tmp_path)}, task="", anchors=[], terms=[],
        selected={("app", "app.py")}, project_root=tmp_path.parent, result=EvidenceSet(),
    )
    assert context["guardrails"]
    for result in (check, lk.query_living_knowledge(tmp_path), lk.diagnose_living_knowledge(tmp_path), context):
        assert secret not in json.dumps(result)
        assert "<redacted>" in json.dumps(result)


def test_newly_active_secret_is_hidden_in_drift_and_embedded_metadata(tmp_path, monkeypatch):
    secret = "newly-private"
    path = tmp_path / f"{secret}.py"
    atomic_write_text(path, "bad")
    lk.record_pitfall(tmp_path, title=secret, symptom=secret, prevention_rule=secret,
                      pitfall_id=secret, forbidden_regex="bad", anchors=[path.name])
    atomic_write_text(path, "bad()")
    monkeypatch.setenv("TEST_SECRET", secret)
    check = lk.check_guardrails(tmp_path)
    assert check["violations"] and check["warnings"]
    assert secret not in json.dumps(check)
    assert secret not in json.dumps(lk.query_living_knowledge(tmp_path))


def test_disjoint_repetitions_and_alternatives_still_enforced(tmp_path):
    lk.record_pitfall(tmp_path, **REPORT, forbidden_regex=r"\d+\s+(?:foo|bar)+")
    atomic_write_text(tmp_path / "app.py", "42 foobar")
    assert lk.diagnose_living_knowledge(tmp_path)["status"] == "ok"
    assert lk.check_guardrails(tmp_path)["status"] == "FAIL"
