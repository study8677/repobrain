"""Unit tests for repobrain_engine.hub.living_knowledge."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.contracts import EvidenceSpan
from repobrain_engine.hub.living_knowledge import (
    DECISIONS_FILENAME,
    GUARDRAILS_FILENAME,
    PITFALLS_FILENAME,
    LivingKnowledgeError,
    anchor_to_evidence_span,
    check_guardrails,
    derive_forbidden_regex,
    file_sha256,
    format_living_knowledge_for_ask,
    glob_match,
    load_decisions,
    load_guardrails,
    load_legacy_decisions_md,
    load_pitfalls,
    load_rules_md,
    pitfall_similarity,
    query_living_knowledge,
    rebaseline_anchors,
    record_decision,
    record_pitfall,
    render_living_knowledge_markdown,
    verify_record_freshness,
)


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Pitfall & decision CRUD, anchors, path safety, validation
# ---------------------------------------------------------------------------


def test_first_writer_validates_created_directory_without_resolving_busy_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path.resolve()
    control = root / ".repobrain"
    lock = control / lk.LOCK_FILENAME
    resolve = Path.resolve

    def resolve_during_creation(path: Path, *args, **kwargs) -> Path:
        if path == lock:
            raise PermissionError("Windows sharing violation")
        if path == control and path.exists():
            # Another writer created the directory after the initial path check.
            return root.parent / "outside"
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_during_creation)
    with pytest.raises(LivingKnowledgeError, match="Control path escapes the workspace"), lk._store_lock(root):
        pytest.fail("Acquired a lock outside the workspace")
    assert not lock.exists()


def test_record_and_load_pitfall_with_anchors_and_evidence_span(tmp_path: Path) -> None:
    src = _write(
        tmp_path,
        "engine/runner.py",
        "import subprocess\n\ndef run_cmd(cmd):\n    return subprocess.run(cmd, encoding='utf-8')\n",
    )
    span = EvidenceSpan(file="engine/runner.py", start_line=3, end_line=4, excerpt="def run_cmd")

    created = record_pitfall(
        tmp_path,
        title="Subprocess encoding on Windows",
        symptom="subprocess.run(text=True) fails with UnicodeDecodeError on Windows",
        root_cause="Default locale codec on Windows is cp1252/gbk instead of UTF-8",
        prevention_rule="Always pass `encoding='utf-8'` and never call `subprocess.run(cmd, text=True)` without encoding.",
        scope=["engine/runner.py"],
        anchors=[
            span,
            {"file": "engine/runner.py", "line": 3, "end_line": 4, "symbol": "run_cmd", "quote": "subprocess.run"},
        ],
        terms=["Windows", "encoding", "subprocess"],
        expires_at="2027-06-30",
        now=_utc(2026, 6, 1),
    )

    assert created["recording"] == {
        "action": "created",
        "match": None,
        "similarity": None,
        "escalated": False,
    }
    assert created["status"] == "active"
    assert created["base_status"] == "active"
    assert created["is_fresh"] is True
    assert created["recurrence_count"] == 1
    assert created["guardrail"] is None
    assert created["expires_at"] == "2027-06-30"
    assert len(created["anchors"]) == 2
    expected_sha = file_sha256(src)
    assert all(a["sha256"] == expected_sha for a in created["anchors"])

    converted = anchor_to_evidence_span(created["anchors"][0])
    assert converted == EvidenceSpan(
        file="engine/runner.py", start_line=3, end_line=4, excerpt="def run_cmd"
    )

    loaded = load_pitfalls(tmp_path, now=_utc(2026, 6, 2))
    assert len(loaded) == 1
    assert loaded[0]["id"] == created["id"]
    assert loaded[0]["source"] == f".repobrain/{PITFALLS_FILENAME}"


@pytest.mark.parametrize("kind", ["pitfall", "decision"])
def test_only_production_anchors_are_recorded(tmp_path, kind):
    def record(anchors, *, dry_run=False):
        if kind == "pitfall":
            return record_pitfall(
                tmp_path, title="Retries", symptom="Duplicates", prevention_rule="Deduplicate",
                anchors=anchors, dry_run=dry_run,
            )
        return record_decision(
            tmp_path, decision="Deduplicate", rationale="Retries", anchors=anchors, dry_run=dry_run,
        )

    tests = [
        "tests/fixture.py:1",
        {"path": "src/contest.test.ts", "line": 1},
        EvidenceSpan(file="src/protest_test.go", start_line=1, end_line=1, excerpt="check"),
        "src/test_latest.py", "src/__tests__/service.ts", "src/feature.spec.js",
    ]
    for path in ("tests/fixture.py", "src/contest.test.ts", "src/protest_test.go"):
        _write(tmp_path, path, "check()\n")
    for dry_run in (True, False):
        with pytest.raises(ValueError, match="Test-only anchors.*production"):
            record(tests, dry_run=dry_run)
    assert not (tmp_path / ".repobrain").exists()

    production = ["src/latest.py", "attestation.py", "contest.ts", "protest.go"]
    for path in production:
        _write(tmp_path, path, "load()\n")
    mixed = [*tests, "src/latest.py:1", {"file": "attestation.py", "symbol": "load"}, *production[2:]]
    for dry_run in (True, False):
        view = record(mixed, dry_run=dry_run)
        assert [anchor["file"] for anchor in view["anchors"]] == production
    with pytest.raises(ValueError, match="Test-only anchors"):
        record(tests)
    load = load_pitfalls if kind == "pitfall" else load_decisions
    stored, = load(tmp_path)
    assert stored["recurrence_count"] == 1
    assert stored["anchors"] == view["anchors"]

    with pytest.raises(FileNotFoundError, match="missing.py"):
        record([*tests, "missing.py"])
    with pytest.raises(ValueError, match="escapes the workspace"):
        record(["../tests/outside.py", "contest.ts"])


def test_file_sha256_normalises_crlf(tmp_path: Path) -> None:
    lf = tmp_path / "lf.py"
    crlf = tmp_path / "crlf.py"
    lf.write_bytes(b"a = 1\nb = 2\n")
    crlf.write_bytes(b"a = 1\r\nb = 2\r\n")
    assert file_sha256(lf) == file_sha256(crlf)


def test_anchor_validation_rejects_traversal_missing_and_mismatched_spans(tmp_path: Path) -> None:
    outside = tmp_path.parent / "secret_outside.txt"
    outside.write_text("do not read\n", encoding="utf-8")
    _write(tmp_path, "src/app.py", "def ok():\n    return 1\n")

    # Path traversal via ..
    with pytest.raises(ValueError, match="escapes the workspace"):
        record_pitfall(
            tmp_path,
            title="t",
            symptom="s",
            prevention_rule="r",
            anchors=["../secret_outside.txt"],
        )

    # Absolute path outside workspace
    with pytest.raises(ValueError, match="escapes the workspace"):
        record_pitfall(
            tmp_path,
            title="t",
            symptom="s",
            prevention_rule="r",
            anchors=[str(outside)],
        )

    # Symlink escaping workspace
    link = tmp_path / "src" / "escape.txt"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="escapes the workspace"):
        record_pitfall(
            tmp_path,
            title="t",
            symptom="s",
            prevention_rule="r",
            anchors=["src/escape.txt"],
        )

    # Non-existent file
    with pytest.raises(FileNotFoundError, match="does not exist"):
        record_pitfall(
            tmp_path,
            title="t",
            symptom="s",
            prevention_rule="r",
            anchors=["src/missing.py"],
        )

    # Out-of-bounds line range
    with pytest.raises(ValueError, match="outside the file"):
        record_pitfall(
            tmp_path,
            title="t",
            symptom="s",
            prevention_rule="r",
            anchors=["src/app.py:1-99"],
        )

    # Missing quote in anchored lines
    with pytest.raises(ValueError, match="quote not found"):
        record_pitfall(
            tmp_path,
            title="t",
            symptom="s",
            prevention_rule="r",
            anchors=[{"file": "src/app.py", "line": 1, "quote": "not_there"}],
        )

    # Missing symbol in anchored lines
    with pytest.raises(ValueError, match="symbol"):
        record_pitfall(
            tmp_path,
            title="t",
            symptom="s",
            prevention_rule="r",
            anchors=[{"file": "src/app.py", "line": 1, "symbol": "missing_fn"}],
        )


def test_expires_at_validation_on_write(tmp_path: Path) -> None:
    for bad in ("2026-02-30", "not-a-date", "2026-12-31T12:00:00", "2026/12/31"):
        with pytest.raises(ValueError, match="expires_at"):
            record_pitfall(
                tmp_path,
                title="Bad expiry",
                symptom="Bad expiry symptom",
                prevention_rule="Use ISO-8601",
                expires_at=bad,
            )


@pytest.mark.parametrize(("expiry", "cutoff"), [
    ("9999-12-30", _utc(9999, 12, 31)),
    ("9999-12-31", None),
    ("9999-12-31T23:59:59.999999Z", datetime.max.replace(tzinfo=timezone.utc)),
])
def test_expiry_at_last_utc_instant(tmp_path, expiry, cutoff):
    record_decision(tmp_path, decision="Keep API", rationale="Compatibility", expires_at=expiry)
    record, = load_decisions(tmp_path, now=datetime.max.replace(tzinfo=timezone.utc))
    assert lk.expiry_cutoff(expiry) == cutoff
    assert record["is_expired"] == (cutoff is not None)


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
def test_unrepresentable_utc_expiry_is_a_validation_error(value):
    for expiry in (value, datetime.fromisoformat(value)):
        with pytest.raises(ValueError, match="expires_at"):
            lk.normalize_expires_at(expiry)


def test_malformed_jsonl_and_guardrails_raise_clearly(tmp_path: Path) -> None:
    repobrain = tmp_path / ".repobrain"
    repobrain.mkdir()
    (repobrain / PITFALLS_FILENAME).write_text("{not valid json\n", encoding="utf-8")
    with pytest.raises(LivingKnowledgeError, match=r"pitfalls\.jsonl:1"):
        load_pitfalls(tmp_path)

    (repobrain / DECISIONS_FILENAME).write_text('{"id":"d1"}\n', encoding="utf-8")
    with pytest.raises(LivingKnowledgeError, match=r"decisions\.jsonl:1"):
        load_decisions(tmp_path)

    (repobrain / GUARDRAILS_FILENAME).write_text('{"schema_version": 99, "guardrails": []}', encoding="utf-8")
    with pytest.raises(LivingKnowledgeError, match="schema_version"):
        load_guardrails(tmp_path)


def test_record_decision_upsert_and_legacy_log_md(tmp_path: Path) -> None:
    _write(tmp_path, "engine/storage.py", "def atomic_write_text(): pass\n")

    first = record_decision(
        tmp_path,
        decision_id="use-atomic-writes",
        title="Atomic writes for control state",
        decision="Always persist state via atomic_write_text/atomic_write_json.",
        rationale="Avoid half-written files on crash.",
        invariants=["No direct open(..., 'w') on .repobrain state files"],
        scope=["engine/storage.py"],
        anchors=["engine/storage.py:1"],
        now=_utc(2026, 6, 1, 10, 0),
    )
    assert first["recording"]["action"] == "created"
    assert first["recording"]["log_md"] == ".repobrain/decisions/log.md"
    log_path = tmp_path / ".repobrain" / "decisions" / "log.md"
    assert log_path.is_file()
    log_text = log_path.read_text(encoding="utf-8")
    assert "**Decision:** Always persist state via atomic_write_text/atomic_write_json." in log_text

    # Upsert updates decisions.jsonl without duplicating log.md
    updated = record_decision(
        tmp_path,
        decision_id="use-atomic-writes",
        title="Atomic writes for control state",
        decision="Always persist state via atomic_write_text/atomic_write_json.",
        rationale="Avoid half-written files on crash or power loss.",
        now=_utc(2026, 6, 2, 10, 0),
    )
    assert updated["recording"] == {"action": "updated", "log_md": None}
    assert updated["created_at"] == first["created_at"]
    assert updated["updated_at"] != first["updated_at"]
    assert updated["invariants"] == ["No direct open(..., 'w') on .repobrain state files"]
    assert len(load_decisions(tmp_path)) == 1
    assert log_path.read_text(encoding="utf-8") == log_text


# ---------------------------------------------------------------------------
# Drift, expiry, precedence, and rebaselining
# ---------------------------------------------------------------------------


def test_drift_on_file_edit_and_delete_and_rebaseline(tmp_path: Path) -> None:
    src = _write(tmp_path, "engine/mcp.py", "def handle():\n    return 'ok'\n")
    rec = record_pitfall(
        tmp_path,
        pitfall_id="no-global-env",
        title="Do not mutate os.environ in MCP server",
        symptom="Concurrent MCP requests corrupt each other via os.environ",
        prevention_rule="Never mutate `os.environ` per request; use `ContextVar` instead.",
        scope=["engine/mcp.py"],
        anchors=[{"file": "engine/mcp.py", "line": 1, "end_line": 2, "symbol": "handle", "quote": "return 'ok'"}],
        now=_utc(2026, 6, 1),
    )
    assert rec["status"] == "active"

    # Edit file so SHA-256 changes and quote disappears
    src.write_text("def handle():\n    return 'changed'\n", encoding="utf-8")
    drifted = load_pitfalls(tmp_path, now=_utc(2026, 6, 2))[0]
    assert drifted["status"] == "needs_review"
    assert drifted["base_status"] == "active"
    assert drifted["is_drifted"] is True
    assert drifted["is_fresh"] is False
    assert drifted["drift"][0]["reason"] == "changed"
    assert "quote" in drifted["drift"][0]["detail"]

    # Edit file back to keep symbol/quote but add a comment, then rebaseline
    src.write_text("def handle():\n    return 'ok'\n# reviewed\n", encoding="utf-8")
    rebased = rebaseline_anchors(tmp_path, "no-global-env", kind="pitfall", now=_utc(2026, 6, 3))
    assert rebased["status"] == "active"
    assert rebased["is_fresh"] is True
    assert rebased["anchors"][0]["sha256"] == file_sha256(src)

    # Delete anchored file -> missing drift
    src.unlink()
    missing = load_pitfalls(tmp_path, now=_utc(2026, 6, 4))[0]
    assert missing["status"] == "needs_review"
    assert missing["drift"][0]["reason"] == "missing"
    assert "deleted or moved" in missing["drift_reasons"][0]


def test_expiry_and_status_precedence_for_graduated_pitfall(tmp_path: Path) -> None:
    src = _write(tmp_path, "app/worker.py", "x = 1\n")
    # Hit 1
    record_pitfall(
        tmp_path,
        pitfall_id="no-eval",
        title="Avoid eval",
        symptom="Calling eval executes untrusted code",
        prevention_rule="Never call `eval(` in worker code.",
        scope=["app/worker.py"],
        anchors=["app/worker.py"],
        expires_at="2026-06-10",
        now=_utc(2026, 6, 1),
    )
    # Hit 2 -> graduates
    grad = record_pitfall(
        tmp_path,
        pitfall_id="no-eval",
        title="Avoid eval",
        symptom="Calling eval executes untrusted code",
        prevention_rule="Never call `eval(` in worker code.",
        scope=["app/worker.py"],
        anchors=["app/worker.py"],
        now=_utc(2026, 6, 2),
    )
    assert grad["status"] == "graduated_to_guardrail"
    assert grad["was_graduated"] is True

    # Valid through the end of 2026-06-10 UTC
    end_of_day = load_pitfalls(tmp_path, now=datetime(2026, 6, 10, 23, 59, 59, tzinfo=timezone.utc))[0]
    assert end_of_day["status"] == "graduated_to_guardrail"
    assert end_of_day["is_expired"] is False

    # Drifted before expiry -> needs_review, preserving was_graduated & guardrail
    src.write_text("x = 2\n", encoding="utf-8")
    drifted = load_pitfalls(tmp_path, now=_utc(2026, 6, 10, 12, 0))[0]
    assert drifted["status"] == "needs_review"
    assert drifted["base_status"] == "graduated_to_guardrail"
    assert drifted["was_graduated"] is True
    assert drifted["guardrail"] is not None
    assert drifted["is_drifted"] is True
    assert drifted["is_expired"] is False

    # Expired + drifted -> expired takes precedence, while drift_reasons & guardrail stay visible
    expired = load_pitfalls(tmp_path, now=_utc(2026, 6, 11, 0, 0))[0]
    assert expired["status"] == "expired"
    assert expired["base_status"] == "graduated_to_guardrail"
    assert expired["was_graduated"] is True
    assert expired["guardrail"] is not None
    assert expired["is_expired"] is True
    assert expired["is_drifted"] is True
    assert expired["drift_reasons"]


def test_verify_record_freshness_datetime_cutoff(tmp_path: Path) -> None:
    record = {
        "id": "d-temp",
        "title": "Temp workaround",
        "decision": "Pin dependency",
        "rationale": "Upstream bug",
        "invariants": [],
        "scope": [],
        "anchors": [],
        "expires_at": "2026-06-15T12:00:00Z",
        "status": "active",
        "created_at": "2026-06-01T00:00:00+00:00",
        "updated_at": "2026-06-01T00:00:00+00:00",
    }
    before = verify_record_freshness(tmp_path, record, now=_utc(2026, 6, 15, 11, 59))
    at_cutoff = verify_record_freshness(tmp_path, record, now=_utc(2026, 6, 15, 12, 0))
    assert before["status"] == "active" and before["is_expired"] is False
    assert at_cutoff["status"] == "expired" and at_cutoff["is_expired"] is True


# ---------------------------------------------------------------------------
# 2-hit guardrail escalation (English, Chinese, explicit, scope isolation)
# ---------------------------------------------------------------------------


def test_two_hit_escalation_english_similarity_and_guardrails_sync(tmp_path: Path) -> None:
    _write(tmp_path, "engine/hub/runner.py", "import os\n")

    first = record_pitfall(
        tmp_path,
        title="Avoid os.system shell calls",
        symptom="Calling os.system breaks argument quoting on Windows",
        prevention_rule="Never call `os.system(`; use `subprocess.run` instead.",
        scope=["engine/hub"],
        anchors=["engine/hub/runner.py"],
        terms=["shell"],
        now=_utc(2026, 6, 1),
    )
    assert first["recurrence_count"] == 1
    assert first["status"] == "active"
    assert load_guardrails(tmp_path) == []

    second = record_pitfall(
        tmp_path,
        title="Avoid os.system shell invocation",
        symptom="Calling os.system breaks argument quoting on Windows paths",
        prevention_rule="Never call `os.system(`; use `subprocess.run` instead.",
        scope=["engine/hub/runner.py"],
        terms=["windows"],
        now=_utc(2026, 6, 2),
    )
    assert second["id"] == first["id"]
    assert second["recording"]["action"] == "merged"
    assert second["recording"]["match"] == "similarity"
    assert second["recording"]["escalated"] is True
    assert second["recurrence_count"] == 2
    assert second["status"] == "graduated_to_guardrail"
    assert second["terms"] == ["shell", "windows"]
    assert second["guardrail"] is not None
    assert second["guardrail"]["forbidden_regex"] == r"os\.system\("
    assert "engine/hub/**" in second["guardrail"]["scope_glob"]
    assert "rb check-guardrails" in second["guardrail"]["ci_check_snippet"]

    guardrails = load_guardrails(tmp_path)
    assert len(guardrails) == 1
    assert guardrails[0]["id"] == f"guardrail-{first['id']}"
    assert guardrails[0]["pitfall_id"] == first["id"]


def test_two_hit_escalation_chinese_similarity(tmp_path: Path) -> None:
    _write(tmp_path, "engine/hub/mcp_server.py", "state = {}\n")

    first = record_pitfall(
        tmp_path,
        title="MCP 长驻进程禁止直接修改全局环境变量",
        symptom="请求处理中直接修改 os.environ 导致并发请求串味",
        prevention_rule="禁止直接修改 `os.environ`，应改用 `ContextVar`。",
        scope=["engine/hub"],
        anchors=["engine/hub/mcp_server.py"],
        now=_utc(2026, 6, 1),
    )
    assert first["recurrence_count"] == 1

    second = record_pitfall(
        tmp_path,
        title="MCP 长驻进程不要直接修改全局环境变量",
        symptom="请求处理时直接修改 os.environ 造成并发请求串味",
        prevention_rule="禁止直接修改 `os.environ`，必须使用 `ContextVar`。",
        scope=["engine/hub/mcp_server.py"],
        now=_utc(2026, 6, 2),
    )
    assert second["id"] == first["id"]
    assert second["recording"]["match"] == "similarity"
    assert second["recording"]["escalated"] is True
    assert second["recurrence_count"] == 2
    assert second["status"] == "graduated_to_guardrail"
    assert second["guardrail"]["forbidden_regex"] == r"os\.environ"


def test_disjoint_scopes_do_not_merge(tmp_path: Path) -> None:
    _write(tmp_path, "alpha/a.py", "x = 1\n")
    _write(tmp_path, "beta/b.py", "x = 1\n")

    p1 = record_pitfall(
        tmp_path,
        pitfall_id="alpha-eval",
        title="Avoid eval",
        symptom="eval runs untrusted strings",
        prevention_rule="Never call `eval(`.",
        scope=["alpha"],
        anchors=["alpha/a.py"],
    )
    p2 = record_pitfall(
        tmp_path,
        pitfall_id="beta-eval",
        title="Avoid eval",
        symptom="eval runs untrusted strings",
        prevention_rule="Never call `eval(`.",
        scope=["beta"],
        anchors=["beta/b.py"],
    )
    assert p1["id"] != p2["id"]
    assert len(load_pitfalls(tmp_path)) == 2


def test_derive_forbidden_regex_polarity_cases() -> None:
    assert derive_forbidden_regex("Never call `os.system(`; use `subprocess.run` instead.") == r"os\.system\("
    assert derive_forbidden_regex("Use `ContextVar` instead of `os.environ[`.") == r"os\.environ\["
    assert derive_forbidden_regex("禁止直接修改 `os.environ`，应改用 `ContextVar`") == r"os\.environ"
    assert derive_forbidden_regex("Avoid silent fallback", symptom="Found `except Exception: pass`") == (
        r"except\ Exception:\ pass"
    )
    assert derive_forbidden_regex("Always pass `encoding='utf-8'`") is None


def test_guardrail_ids_round_trip_across_length_boundary(tmp_path):
    ids = ["Z", "a" * 118, *("a" * length for length in range(119, 129)), "a" * 127 + "_"]
    expected = {}
    for pid in ids:
        args = {"title": "Retired API", "symptom": "Bad result", "prevention_rule": "Use v2",
                "pitfall_id": pid, "forbidden_regex": "old_api"}
        preview = record_pitfall(tmp_path, **args, dry_run=True)
        saved = record_pitfall(tmp_path, **args)
        assert saved["guardrail"] == preview["guardrail"]
        rule = saved["guardrail"]
        assert rule["pitfall_id"] == pid and rule["id"] in rule["ci_check_snippet"]
        if len(pid) <= 118:
            assert rule["id"] == "guardrail-" + pid
        expected[pid] = rule
        assert {p["id"]: p["guardrail"] for p in load_pitfalls(tmp_path)} == expected
        assert {g["pitfall_id"]: g for g in load_guardrails(tmp_path)} == expected
    assert len({rule["id"] for rule in expected.values()}) == len(ids)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("target", ["pitfall", "envelope"])
def test_preflight_rejects_invalid_generated_rule_before_either_write(tmp_path, monkeypatch, target, dry_run):
    pid = "a" * 119
    args = {"title": "Retired API", "symptom": "Bad result", "prevention_rule": "Use v2",
            "pitfall_id": pid, "forbidden_regex": "old_api"}
    record_pitfall(tmp_path, **args)
    control = tmp_path / ".repobrain"
    before = {p: p.read_bytes() for p in control.iterdir()}
    if target == "pitfall":
        build = lk._build_guardrail
        monkeypatch.setattr(lk, "_build_guardrail", lambda *a, **kw: {**build(*a, **kw), "id": "guardrail-" + pid})
    else:
        merge = lk._merged_guardrails
        monkeypatch.setattr(lk, "_merged_guardrails", lambda *a: [{**merge(*a)[0], "id": "guardrail-" + pid}])
    with pytest.raises(LivingKnowledgeError, match="guardrail id"):
        record_pitfall(tmp_path, **args, dry_run=dry_run)
    assert {p: p.read_bytes() for p in control.iterdir()} == before


def test_explicit_guardrail_graduates_immediately_and_survives_recurrence(tmp_path: Path) -> None:
    _write(tmp_path, "engine/mod.py", "ok = True\n")
    first = record_pitfall(
        tmp_path,
        pitfall_id="no-bare-except",
        title="No silent bare except",
        symptom="except Exception: pass hides failures",
        prevention_rule="Log or re-raise exceptions.",
        scope=["engine"],
        forbidden_regex=r"except\s+Exception\s*:\s*pass",
        scope_glob=["engine/**/*.py"],
        exclude_glob=["engine/tests/**"],
        case_sensitive=False,
    )
    assert first["status"] == "graduated_to_guardrail"
    assert first["recording"]["escalated"] is True
    assert first["guardrail"]["source"] == "explicit"

    second = record_pitfall(
        tmp_path,
        pitfall_id="no-bare-except",
        title="No silent bare except",
        symptom="except Exception: pass hides failures",
        prevention_rule="Log or re-raise exceptions.",
    )
    assert second["recurrence_count"] == 2
    assert second["guardrail"]["forbidden_regex"] == r"except\s+Exception\s*:\s*pass"
    assert second["guardrail"]["exclude_glob"] == ["engine/tests/**"]
    assert second["guardrail"]["case_sensitive"] is False


# ---------------------------------------------------------------------------
# check_guardrails (PASS, FAIL, line numbers, globs, skip dirs, drift/expiry)
# ---------------------------------------------------------------------------


def test_check_guardrails_pass_fail_exact_lines_and_filters(tmp_path: Path) -> None:
    # An empty workspace has no enforcement coverage.
    empty = check_guardrails(tmp_path)
    assert empty["status"] == "no_executable_guardrails"
    assert empty["passed"] is False
    assert empty["exit_code"] == 0
    assert empty["checked_guardrails"] == 0

    _write(tmp_path, "engine/good.py", "import subprocess\nsubprocess.run(['echo', 'hi'])\n")
    _write(tmp_path, "engine/bad.py", "import os\n\ndef boom():\n    os.system('ls')\n")
    _write(tmp_path, "engine/tests/test_ok.py", "def test_it():\n    os.system('ignored')\n")
    _write(tmp_path, ".git/hook.py", "os.system('git internal')\n")
    _write(tmp_path, "__pycache__/bad.py", "os.system('cache')\n")
    bin_file = tmp_path / "engine" / "blob.py"
    bin_file.write_bytes(b"\x00\x01os.system('binary')")

    record_pitfall(
        tmp_path,
        pitfall_id="no-os-system",
        title="Ban os.system",
        symptom="os.system causes shell injection",
        prevention_rule="Never call `os.system(`.",
        scope=["engine"],
        forbidden_regex=r"\bos\.system\(",
        scope_glob=["engine/**/*.py"],
        exclude_glob=["engine/tests/**"],
    )

    fail = check_guardrails(tmp_path)
    assert fail["status"] == "FAIL"
    assert fail["passed"] is False
    assert fail["exit_code"] == 1
    assert fail["checked_guardrails"] == 1
    assert fail["checked_files"] == 2  # good.py and bad.py only
    assert len(fail["violations"]) == 1
    v = fail["violations"][0]
    assert v["guardrail_id"] == "guardrail-no-os-system"
    assert v["pitfall_id"] == "no-os-system"
    assert v["file"] == "engine/bad.py"
    assert v["line"] == 4
    assert "os.system('ls')" in v["snippet"]
    assert v["prevention_rule"] == "Never call `os.system(`."

    # Targeting only the clean file passes
    scoped_pass = check_guardrails(tmp_path, target_paths=["engine/good.py"])
    assert scoped_pass["status"] == "PASS"
    assert scoped_pass["exit_code"] == 0
    assert scoped_pass["checked_files"] == 1

    # Fix bad.py -> full workspace passes
    _write(tmp_path, "engine/bad.py", "import subprocess\n\ndef safe():\n    subprocess.run(['ls'])\n")
    clean = check_guardrails(tmp_path)
    assert clean["status"] == "PASS"
    assert clean["exit_code"] == 0
    assert clean["violations"] == []


def test_check_guardrails_drifted_and_expired_handling(tmp_path: Path) -> None:
    anchor = _write(tmp_path, "pkg/code.py", "eval('1')\n")
    record_pitfall(
        tmp_path,
        pitfall_id="ban-eval",
        title="Ban eval",
        symptom="eval is unsafe",
        prevention_rule="Never call `eval(`.",
        scope=["pkg"],
        anchors=["pkg/code.py"],
        forbidden_regex=r"\beval\(",
        scope_glob=["pkg/**"],
        expires_at="2026-06-10",
        now=_utc(2026, 6, 1),
    )

    # Modify file -> drifted
    anchor.write_text("# edited\neval('2')\n", encoding="utf-8")

    # include_drifted=True: still enforces and warns
    enforced = check_guardrails(tmp_path, include_drifted=True, now=_utc(2026, 6, 5))
    assert enforced["status"] == "FAIL"
    assert len(enforced["violations"]) == 1
    assert enforced["violations"][0]["line"] == 2
    assert any("needs review" in w and "still enforced" in w for w in enforced["warnings"])

    # include_drifted=False: skips and warns
    skipped = check_guardrails(tmp_path, include_drifted=False, now=_utc(2026, 6, 5))
    assert skipped["status"] == "no_executable_guardrails"
    assert skipped["checked_guardrails"] == 0
    assert any("include_drifted=False" in w for w in skipped["warnings"])

    # Expired: not enforced and warns
    expired = check_guardrails(tmp_path, include_drifted=True, now=_utc(2026, 6, 11))
    assert expired["status"] == "no_executable_guardrails"
    assert expired["checked_guardrails"] == 0
    assert any("expired" in w for w in expired["warnings"])


def test_check_guardrails_invalid_stored_regex_raises(tmp_path: Path) -> None:
    repobrain = tmp_path / ".repobrain"
    repobrain.mkdir()
    (repobrain / GUARDRAILS_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "guardrails": [
                    {
                        "id": "manual-bad",
                        "pitfall_id": None,
                        "title": "Bad regex",
                        "forbidden_regex": "[unclosed",
                        "scope_glob": ["**"],
                        "exclude_glob": [],
                        "case_sensitive": True,
                        "message": "broken",
                        "ci_check_snippet": "rb check-guardrails",
                        "source": "manual",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(LivingKnowledgeError, match="Invalid forbidden_regex"):
        check_guardrails(tmp_path)


# ---------------------------------------------------------------------------
# Query, ranking, bilingual retrieval, legacy decisions, Markdown rendering
# ---------------------------------------------------------------------------


def test_query_living_knowledge_ranking_bilingual_rules_and_legacy_decisions(tmp_path: Path) -> None:
    _write(tmp_path, ".repobrain/rules.md", "# Rules\n\nAlways run pytest before finishing.\n")
    _write(
        tmp_path,
        ".repobrain/decisions/log.md",
        "\n## 2026-05-01 09:00:00 UTC\n\n**Decision:** Keep CLI wrapper thin.\n\n"
        "**Rationale:** All knowledge logic belongs in repobrain_engine.\n",
    )
    anchor_active = _write(tmp_path, "engine/hub/storage.py", "def atomic_write_json(): pass\n")
    anchor_drifted = _write(tmp_path, "engine/hub/mcp_server.py", "def serve(): pass\n")

    # 1) Active pitfall
    record_pitfall(
        tmp_path,
        pitfall_id="lock-file-race",
        title="OS file locks instead of PID files",
        symptom="PID lock files race on concurrent refresh",
        prevention_rule="Use flock/LockFileEx OS locks in storage.",
        scope=["engine/hub/storage.py"],
        anchors=["engine/hub/storage.py"],
        terms=["lock", "concurrency"],
        now=_utc(2026, 6, 1),
    )

    # 2) Graduated guardrail pitfall (Chinese + English)
    for day in (1, 2):
        record_pitfall(
            tmp_path,
            pitfall_id="cn-env-isolation",
            title="并发请求禁止修改 os.environ",
            symptom="修改全局环境变量导致多任务隔离失效",
            prevention_rule="禁止修改 `os.environ`，使用 `ContextVar` 做请求隔离。",
            scope=["engine/hub"],
            anchors=["engine/hub/storage.py"],
            terms=["环境变量", "ContextVar", "concurrency"],
            now=_utc(2026, 6, day),
        )

    # 3) Drifted pitfall
    record_pitfall(
        tmp_path,
        pitfall_id="drifted-mcp",
        title="Drifted MCP pitfall",
        symptom="Concurrency bug in MCP server",
        prevention_rule="Check MCP server concurrency.",
        scope=["engine/hub/mcp_server.py"],
        anchors=["engine/hub/mcp_server.py"],
        terms=["concurrency"],
        now=_utc(2026, 6, 1),
    )
    anchor_drifted.write_text("def serve():\n    return 'updated'\n", encoding="utf-8")

    # 4) Expired pitfall
    record_pitfall(
        tmp_path,
        pitfall_id="expired-temp",
        title="Expired concurrency workaround",
        symptom="Old concurrency issue",
        prevention_rule="Temporary mutex.",
        scope=["engine/hub"],
        terms=["concurrency"],
        expires_at="2026-06-05",
        now=_utc(2026, 6, 1),
    )

    # Structured decision (also mirrored to log.md — must NOT duplicate in query!)
    record_decision(
        tmp_path,
        decision_id="contextvar-isolation",
        title="Request isolation via ContextVar",
        decision="Use ContextVar for per-request concurrency config.",
        rationale="Avoid mutating os.environ in long-lived MCP processes.",
        invariants=["Never mutate os.environ per request"],
        scope=["engine/hub"],
        anchors=["engine/hub/storage.py"],
        now=_utc(2026, 6, 1),
    )

    result = query_living_knowledge(
        tmp_path,
        "concurrency",
        paths=["engine/hub/storage.py"],
        now=_utc(2026, 6, 10),
    )

    assert result["rules"]["path"] == ".repobrain/rules.md"
    assert "Always run pytest" in result["rules"]["content"]
    assert result["rules"]["truncated"] is False

    # Tier ordering: graduated_to_guardrail -> active -> needs_review -> expired
    ids = [p["id"] for p in result["pitfalls"]]
    assert ids == ["cn-env-isolation", "lock-file-race", "drifted-mcp", "expired-temp"]
    assert len(result["guardrails"]) == 1
    assert result["guardrails"][0]["id"] == "guardrail-cn-env-isolation"
    assert any("[NEEDS_REVIEW]" in w and "drifted-mcp" in w for w in result["warnings"])
    assert any("[EXPIRED]" in w and "expired-temp" in w for w in result["warnings"])

    # Structured decision is returned once (not duplicated with its log.md mirror)
    assert [d["id"] for d in result["decisions"]] == ["contextvar-isolation"]

    # Chinese query matches the Chinese pitfall
    cn_result = query_living_knowledge(tmp_path, "多任务环境变量隔离", now=_utc(2026, 6, 10))
    assert cn_result["pitfalls"][0]["id"] == "cn-env-isolation"

    # Legacy decision from log.md is retrievable when queried
    legacy_result = query_living_knowledge(tmp_path, "thin CLI wrapper", now=_utc(2026, 6, 10))
    assert any(d.get("legacy") is True and "Keep CLI wrapper thin" in d["decision"] for d in legacy_result["decisions"])
    assert len(load_legacy_decisions_md(tmp_path)) == 2  # pre-existing + mirrored

    # Markdown rendering marks guardrails, drifted, expired clearly
    md = render_living_knowledge_markdown(result)
    assert "## RepoBrain Living Knowledge" in md
    assert "[GUARDRAIL]" in md
    assert "[NEEDS_REVIEW - SOURCE DRIFTED]" in md
    assert "[EXPIRED]" in md
    assert "### Freshness Warnings" in md

    # format_living_knowledge_for_ask matches render(query(...))
    assert format_living_knowledge_for_ask(
        tmp_path, "concurrency", paths=["engine/hub/storage.py"], now=_utc(2026, 6, 10)
    ) == md

    # rules.md helper returns None when absent
    assert anchor_active.exists()


def test_load_rules_md_missing_and_empty(tmp_path: Path) -> None:
    assert load_rules_md(tmp_path) is None
    _write(tmp_path, ".repobrain/rules.md", "   \n\n")
    assert load_rules_md(tmp_path) is None


# ---------------------------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------------------------


def test_secret_redaction_across_writes_reads_and_guardrail_snippets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_LIVE_TOKEN", "super-secret-env-token-999")
    _write(
        tmp_path,
        "app/client.py",
        'def connect():\n    os.system("curl -H \'Authorization: Bearer topsecret123456\'")\n',
    )
    _write(tmp_path, ".repobrain/rules.md", "Never commit OPENAI_API_KEY=sk-live1234567890.\n")

    pitfall = record_pitfall(
        tmp_path,
        pitfall_id="secret-check",
        title="Leak sk-abc1234567890 in logs",
        symptom="Found Bearer mysecrettoken12345 and super-secret-env-token-999 in logs",
        root_cause="OPENAI_API_KEY=rawkey12345678 was logged",
        prevention_rule="Never log `Authorization: Bearer` tokens or call `os.system(`.",
        scope=["app"],
        anchors=["app/client.py"],
        forbidden_regex=r"\bos\.system\(",
        scope_glob=["app/**"],
    )
    raw_pitfalls = (tmp_path / ".repobrain" / PITFALLS_FILENAME).read_text(encoding="utf-8")
    raw_guardrails = (tmp_path / ".repobrain" / GUARDRAILS_FILENAME).read_text(encoding="utf-8")
    for leaked in ("sk-abc1234567890", "mysecrettoken12345", "super-secret-env-token-999", "rawkey12345678"):
        assert leaked not in raw_pitfalls
        assert leaked not in raw_guardrails
        assert leaked not in json.dumps(pitfall)

    record_decision(
        tmp_path,
        decision_id="redact-dec",
        decision="Never store API_KEY=secretvalue12345 in state.",
        rationale="Token sk-xyz9876543210 must be redacted.",
    )
    raw_decisions = (tmp_path / ".repobrain" / DECISIONS_FILENAME).read_text(encoding="utf-8")
    raw_log = (tmp_path / ".repobrain" / "decisions" / "log.md").read_text(encoding="utf-8")
    for leaked in ("secretvalue12345", "sk-xyz9876543210"):
        assert leaked not in raw_decisions
        assert leaked not in raw_log

    rules = load_rules_md(tmp_path)
    assert rules is not None and "sk-live1234567890" not in rules["content"]

    # Guardrail check redacts secrets in violation snippets
    check = check_guardrails(tmp_path)
    assert check["status"] == "FAIL"
    assert "topsecret123456" not in check["violations"][0]["snippet"]
    assert "<redacted>" in check["violations"][0]["snippet"]

    # Refuses persisting a secret directly inside forbidden_regex
    with pytest.raises(ValueError, match="secret"):
        record_pitfall(
            tmp_path,
            title="Bad regex with secret",
            symptom="s",
            prevention_rule="r",
            forbidden_regex="sk-realkey1234567890",
        )


def test_glob_match_and_similarity_helpers() -> None:
    assert glob_match("engine/a/b.py", "engine/**/*.py") is True
    assert glob_match("engine/b.py", "engine/**/*.py") is True
    assert glob_match("cli/b.py", "engine/**/*.py") is False
    assert glob_match("deep/nested/file.py", "*.py") is True
    assert pitfall_similarity(
        {"title": "Windows encoding error", "symptom": "subprocess fails", "prevention_rule": "pass encoding"},
        {"title": "Windows encoding error", "symptom": "subprocess fails", "prevention_rule": "pass encoding"},
    ) == 1.0


def test_explicit_pitfall_id_does_not_merge_via_similarity(tmp_path: Path) -> None:
    _write(tmp_path, "engine/hub/runner.py", "x = 1\n")

    first = record_pitfall(
        tmp_path,
        pitfall_id="p-1",
        title="Avoid os.system calls",
        symptom="os.system breaks quoting on Windows",
        prevention_rule="Never call `os.system(`.",
        scope=["engine/hub"],
    )
    second = record_pitfall(
        tmp_path,
        pitfall_id="p-2",
        title="Avoid os.system calls",
        symptom="os.system breaks quoting on Windows",
        prevention_rule="Never call `os.system(`.",
        scope=["engine/hub"],
    )
    assert first["id"] == "p-1"
    assert second["id"] == "p-2"
    assert second["recording"]["action"] == "created"
    assert second["recurrence_count"] == 1
    assert len(load_pitfalls(tmp_path)) == 2


def test_shared_title_prefix_with_unrelated_symptom_does_not_merge(tmp_path: Path) -> None:
    _write(tmp_path, "engine/hub/mcp_server.py", "x = 1\n")

    p1 = record_pitfall(
        tmp_path,
        title="MCP server timeout",
        symptom="HTTP transport hangs waiting for remote upstream response",
        prevention_rule="Configure explicit connect and read timeouts on client sessions.",
        scope=["engine/hub"],
    )
    p2 = record_pitfall(
        tmp_path,
        title="MCP server deadlock",
        symptom="Reentrant lock acquisition blocks worker threads forever",
        prevention_rule="Never acquire storage lock inside a nested callback.",
        scope=["engine/hub"],
    )
    assert p1["id"] != p2["id"]
    assert p2["recording"]["action"] == "created"
    assert p2["recurrence_count"] == 1
    assert p2["status"] == "active"
    assert pitfall_similarity(p1, p2) < 0.6


def test_second_hit_backtick_pattern_adopted_for_guardrail_derivation(tmp_path: Path) -> None:
    _write(tmp_path, "engine/hub/runner.py", "os.system('bad')\n")

    first = record_pitfall(
        tmp_path,
        title="Avoid os.system shell calls",
        symptom="Calling os.system breaks argument quoting on Windows",
        prevention_rule="Never call os.system directly; use subprocess.run instead.",
        scope=["engine/hub"],
        now=_utc(2026, 6, 1),
    )
    assert first["guardrail"] is None

    second = record_pitfall(
        tmp_path,
        title="Avoid os.system shell invocation",
        symptom="Calling os.system breaks argument quoting on Windows paths",
        prevention_rule="Never call `os.system(` directly; use `subprocess.run` instead.",
        scope=["engine/hub"],
        now=_utc(2026, 6, 2),
    )
    assert second["id"] == first["id"]
    assert second["recurrence_count"] == 2
    assert second["status"] == "graduated_to_guardrail"
    assert second["guardrail"]["forbidden_regex"] == r"os\.system\("
    check = check_guardrails(tmp_path)
    assert check["status"] == "FAIL"
    assert len(check["violations"]) == 1


def test_query_matches_guardrail_scope_glob_and_standalone_manual_guardrails(tmp_path: Path) -> None:
    _write(tmp_path, "engine/hub/worker.py", "x = 1\n")
    _write(tmp_path, "engine/tests/test_worker.py", "x = 1\n")

    # Pitfall with explicit guardrail scope_glob/exclude_glob but no scope/anchors
    record_pitfall(
        tmp_path,
        pitfall_id="glob-only-guardrail",
        title="Ban pickle loads",
        symptom="pickle.loads executes arbitrary code",
        prevention_rule="Never call `pickle.loads(`.",
        forbidden_regex=r"\bpickle\.loads\(",
        scope_glob=["engine/**/*.py"],
        exclude_glob=["engine/tests/**"],
    )

    # Add a standalone manual guardrail (pitfall_id=None) in guardrails.json
    guardrails_path = tmp_path / ".repobrain" / GUARDRAILS_FILENAME
    payload = json.loads(guardrails_path.read_text(encoding="utf-8"))
    payload["guardrails"].append(
        {
            "id": "manual-no-yaml-load",
            "pitfall_id": None,
            "title": "Ban unsafe yaml.load",
            "forbidden_regex": r"yaml\.load\(",
            "scope_glob": ["engine/**/*.py"],
            "exclude_glob": ["engine/tests/**"],
            "case_sensitive": True,
            "message": "Use yaml.safe_load instead of yaml.load.",
            "ci_check_snippet": "rb check-guardrails --workspace .",
            "source": "manual",
        }
    )
    guardrails_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Path-only query matches pitfall via guardrail.scope_glob, and respects exclude_glob
    hit = query_living_knowledge(tmp_path, "", paths=["engine/hub/worker.py"])
    assert [p["id"] for p in hit["pitfalls"]] == ["glob-only-guardrail"]
    assert {g["id"] for g in hit["guardrails"]} == {
        "guardrail-glob-only-guardrail",
        "manual-no-yaml-load",
    }

    excluded = query_living_knowledge(tmp_path, "", paths=["engine/tests/test_worker.py"])
    assert excluded["pitfalls"] == []
    assert excluded["guardrails"] == []

    # Query-only call (paths=None) still surfaces standalone manual guardrail
    by_query = query_living_knowledge(tmp_path, "unsafe yaml.load")
    assert [g["id"] for g in by_query["guardrails"]] == ["manual-no-yaml-load"]

    # Match-all call (empty query, paths=None) surfaces standalone manual guardrail too
    all_items = query_living_knowledge(tmp_path, "")
    assert "manual-no-yaml-load" in {g["id"] for g in all_items["guardrails"]}


def test_case_insensitive_query_symbols_award_bonus_once_and_preserve_spelling(
    tmp_path: Path,
) -> None:
    record_pitfall(
        tmp_path,
        pitfall_id="parser-only",
        title="One",
        symptom="First check",
        prevention_rule="Keep valid",
        scope=["Parser"],
        now=_utc(2026, 6, 1),
    )
    record_pitfall(
        tmp_path,
        pitfall_id="parser-and-lexer",
        title="Two",
        symptom="Second check",
        prevention_rule="Keep valid",
        scope=["Parser", "Lexer"],
        now=_utc(2026, 6, 1),
    )

    single = query_living_knowledge(tmp_path, "", symbols=["Parser"], now=_utc(2026, 6, 1))
    repeated = query_living_knowledge(tmp_path, "", symbols=["Parser", "Parser"], now=_utc(2026, 6, 1))
    variants = query_living_knowledge(
        tmp_path, "", symbols=["Parser", "parser", "PARSER"], now=_utc(2026, 6, 1)
    )
    distinct = query_living_knowledge(
        tmp_path, "", symbols=["Parser", "Lexer", "parser"], now=_utc(2026, 6, 1)
    )

    for res in (single, repeated, variants):
        assert res["symbols"] == ["Parser"]
        by_id = {p["id"]: p for p in res["pitfalls"]}
        assert by_id["parser-only"]["score"] == 30
        assert by_id["parser-only"]["match_reasons"] == ["symbol:Parser"]
        assert by_id["parser-and-lexer"]["score"] == 30

    assert distinct["symbols"] == ["Parser", "Lexer"]
    distinct_by_id = {p["id"]: p for p in distinct["pitfalls"]}
    assert distinct_by_id["parser-and-lexer"]["score"] == 60
    assert distinct_by_id["parser-and-lexer"]["match_reasons"] == ["symbol:Parser", "symbol:Lexer"]
    assert distinct_by_id["parser-only"]["score"] == 30
