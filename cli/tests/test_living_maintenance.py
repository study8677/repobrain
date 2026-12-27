import json

import pytest
from typer.testing import CliRunner

from rb_cli.cli import app
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.storage import atomic_write_text


def invoke(root, command, *args, code=0):
    result = CliRunner().invoke(app, [command, "-w", str(root), "--json", *args])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.output)


def snapshot(root):
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes())
            for p in (root / ".repobrain").rglob("*") if p.is_file()}


def pitfall(root, **kwargs):
    return lk.record_pitfall(root, pitfall_id="shell", title="Avoid shell",
                             symptom="Broken quoting", prevention_rule="Use argv", **kwargs)


def decision(root, key="policy", **kwargs):
    return lk.record_decision(root, decision="Use a queue", rationale="Ordering",
                              decision_id=key, **kwargs)


def test_diagnose_strict_reports_health_without_writing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()
    clean = invoke("~/repo", "diagnose", "--strict")
    assert clean["status"] == "ok" and not (root / ".repobrain").exists()
    for name in ("a.py", "b.py", "c.py"):
        atomic_write_text(root / name, "value")
    pitfall(root, forbidden_regex="bad", anchors=["a.py"])
    decision(root, anchors=["b.py", "c.py"])
    decision(root, "old", expires_at="2000-01-01")
    decision(root, "current")
    atomic_write_text(root / "b.py", "changed")
    (root / "c.py").unlink()
    before = snapshot(root)
    report = invoke(root, "diagnose")
    assert report == invoke(root, "diagnose", "--strict", code=1)
    assert report["status"] == "warning" and report["schema_version"] == lk.SCHEMA_VERSION
    assert report["freshness"] == dict(active=1, graduated=1, needs_review=1, expired=1)
    assert report["anchor_counts"] == dict(current=1, changed=1, missing=1, unreadable=0)
    assert [(i["id"], i["file"], i["reason"]) for i in report["anchor_issues"]] == [
        ("policy", "b.py", "changed"), ("policy", "c.py", "missing"),
    ]
    text = CliRunner().invoke(app, ["diagnose", "-w", str(root)]).output
    assert "graduated=1" in text and "missing=1" in text and "c.py" in text
    assert snapshot(root) == before


def test_diagnose_reports_bad_store_and_redacts_anchor(tmp_path, monkeypatch):
    path = tmp_path / "personal-key.py"
    atomic_write_text(path, "old")
    pitfall(tmp_path, anchors=[path.name])
    path.unlink()
    monkeypatch.setenv("TEST_TOKEN", "personal-key")
    atomic_write_text(tmp_path / ".repobrain/decisions.jsonl", "{")
    report = invoke(tmp_path, "diagnose", "--strict", code=1)
    assert report["status"] == "error"
    assert report["files"]["decisions.jsonl"]["errors"][0]["line"] == 1
    assert report["anchor_counts"]["missing"] == 1
    assert "personal-key" not in json.dumps(report)


def test_rebaseline_preview_select_apply_and_repeat(tmp_path):
    path = tmp_path / "pay.py"
    atomic_write_text(path, "pay()")
    original = pitfall(tmp_path, forbidden_regex="bad", anchors=[{"file": path.name, "symbol": "pay"}])
    decision(tmp_path, anchors=["pay.py:1"])
    atomic_write_text(path, "pay(1)")
    before = snapshot(tmp_path)
    preview = invoke(tmp_path, "rebaseline", "--id", "shell", "--dry-run")
    assert preview["dry_run"] and preview["updated"] == 0 and before == snapshot(tmp_path)
    change, = preview["changes"]
    anchor, = change["anchors"]
    assert anchor["expected_sha256"] == original["anchors"][0]["sha256"]
    assert anchor["actual_sha256"] == lk.file_sha256(path)
    applied = invoke(tmp_path, "rebaseline", "--id", "shell")
    assert applied["updated"] == 1 and applied["changes"] == preview["changes"]
    assert lk.load_pitfalls(tmp_path)[0]["status"] == "graduated_to_guardrail"
    assert lk.load_decisions(tmp_path)[0]["is_drifted"]
    assert invoke(tmp_path, "rebaseline", "--all-stale")["updated"] == 1
    assert lk.load_decisions(tmp_path)[0]["is_fresh"]
    after = snapshot(tmp_path)
    assert invoke(tmp_path, "rebaseline", "--all-stale")["changes"] == []
    assert snapshot(tmp_path) == after


@pytest.mark.parametrize("replacement", [None, "broken"])
def test_batch_rejects_missing_or_unverifiable_anchor_before_writing(tmp_path, replacement):
    atomic_write_text(tmp_path / "a.py", "shell")
    path = tmp_path / "b.py"
    atomic_write_text(path, "call()")
    pitfall(tmp_path, anchors=["a.py"])
    decision(tmp_path, anchors=[{"file": path.name, "quote": "call()"}])
    atomic_write_text(tmp_path / "a.py", "safe")
    if replacement is None:
        path.unlink()
    else:
        atomic_write_text(path, replacement)
    before = snapshot(tmp_path)
    for args in (["--dry-run"], []):
        result = invoke(tmp_path, "rebaseline", "--all-stale", *args, code=1)
        assert "b.py" in result["error"]
        assert before == snapshot(tmp_path)


def test_rebaseline_rejects_ambiguous_selectors(tmp_path):
    path = tmp_path / "a.py"
    atomic_write_text(path, "old")
    pitfall(tmp_path, anchors=[path.name])
    decision(tmp_path, "shell", anchors=[path.name])
    atomic_write_text(path, "new")
    before = snapshot(tmp_path)
    for args in ([], ["--id", "shell", "--all-stale"], ["--id", "unknown"],
                 ["--id", "shell"], ["--all-stale", "--kind", "other"]):
        assert invoke(tmp_path, "rebaseline", *args, code=1)["error"]
        assert before == snapshot(tmp_path)
    assert invoke(tmp_path, "rebaseline", "--id", "shell", "--kind", "decision")["updated"] == 1
    assert lk.load_pitfalls(tmp_path)[0]["is_drifted"]


@pytest.mark.parametrize("test_only", [False, True])
def test_maintenance_filters_legacy_test_anchors_before_drift_checks(tmp_path, test_only):
    path = tmp_path / "Contest.java"
    atomic_write_text(path, "old")
    pitfall(tmp_path, anchors=[path.name])
    store = tmp_path / ".repobrain" / lk.PITFALLS_FILENAME
    record = json.loads(store.read_text(encoding="utf-8"))
    # Older stores could reference a now-deleted test alongside production code.
    test = {**record["anchors"][0], "file": "Payments.Tests/Helper.cs"}
    record["anchors"] = [test] if test_only else [test, *record["anchors"]]
    atomic_write_text(store, json.dumps(record) + "\n")
    before = snapshot(tmp_path)
    report = invoke(tmp_path, "diagnose")
    assert report["anchor_issues"] == []
    assert report["anchor_counts"] == {
        "current": 0 if test_only else 1, "changed": 0, "missing": 0, "unreadable": 0,
    }
    if test_only:
        assert report["status"] == "error"
        for args in (["--id", "shell", "--dry-run"], ["--all-stale"]):
            assert "Test-only anchors" in invoke(tmp_path, "rebaseline", *args, code=1)["error"]
        assert snapshot(tmp_path) == before
        return

    assert report["status"] == "ok"
    assert invoke(tmp_path, "rebaseline", "--all-stale")["changes"] == []
    atomic_write_text(path, "new")
    preview = invoke(tmp_path, "rebaseline", "--id", "shell", "--dry-run")
    assert [a["file"] for a in preview["changes"][0]["anchors"]] == [path.name]
    assert snapshot(tmp_path) == before
    assert invoke(tmp_path, "rebaseline", "--all-stale")["updated"] == 1
    assert json.loads(store.read_text(encoding="utf-8"))["anchors"] == [
        {**record["anchors"][1], "sha256": lk.file_sha256(path)}
    ]
