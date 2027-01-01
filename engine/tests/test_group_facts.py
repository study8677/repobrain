"""Fact ingestion and recovery must remain source-backed and safe to replay."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from repobrain_engine.config import use_workspace_settings
from repobrain_engine.hub import agents
from repobrain_engine.hub import group_facts as facts
from repobrain_engine.hub.contracts import RefreshStatus
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


@pytest.fixture
def source(tmp_path, monkeypatch):
    text = "def collect(total):\n    if total > 10:\n        return 0\n    return 2\n"
    atomic_write_text(tmp_path / "fees.py", text)
    monkeypatch.setenv("RB_CONTEXT_FACTS", "1")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    with use_workspace_settings(tmp_path):
        group = SimpleNamespace(files=[SimpleNamespace(rel_path="fees.py", content=text)])
        path = tmp_path / ".repobrain/agents/core.md"
        yield tmp_path, path, group


def fact(**changes):
    return {
        "file": "fees.py",
        "symbol": "collect",
        "start_line": 1,
        "end_line": 3,
        "quote": "if total > 10:",
        "statement": "collect waives the fee above 10.",
        "kind": "rule",
        "condition": "total > 10",
        "terms": ["手续费", "免除", "fee"],
        "exceptions": ["A total of 10 is excluded."],
        **changes,
    }


def save(source, payload):
    from repobrain_engine.hub.fact_extraction import apply_review, extract_document

    ws, path, group = source
    result = extract_document(ws, "core", "fees", group, json.dumps(payload))
    apply_review(result, json.dumps({"supported": list(range(len(result.rules()))), "rejected": []}))
    return facts.write_group_document(path, result)


def test_group_analysis_is_checked_before_publication(source):
    ws, path, _group = source
    rendered = save(source, {"claims": [fact(), fact(file="elsewhere.py")]})
    assert "fees.py:1-3" in rendered and "A total of 10" in rendered
    assert path.read_text(encoding="utf-8") == rendered
    assert facts.validate_group_document(path)
    root = path.parents[1]
    snapshot = {
        "head_sha": "a" * 40,
        "file_hashes": {"fees.py": "blob"},
        "groups": {
            "identity": {
                "module": "core", "group_name": "fees", "files": ["fees.py"], "artifact_path": "agents/core.md"
            }
        },
    }
    status = RefreshStatus(refresh_run_id="run", overall_status="success")
    facts.finalize_facts(ws, root, snapshot, status)
    result = json.loads((root / "facts.json").read_text(encoding="utf-8"))
    assert result["head"] == snapshot["head_sha"]
    row = result["groups"]["identity"]
    assert row["rejected"] == 1 and len(row["document"]["claims"]) == 1
    assert "unsupported" in status.warnings[0]
    atomic_write_text(path, "unrelated")
    assert not facts.validate_group_document(path)


@pytest.mark.parametrize(
    "bad",
    [
        [],
        {},
        {"claims": []},
        {"claims": [None]},
        *(
            {"claims": [fact(**values)]}
            for values in [
                {"quote": "not in the source"},
                {"start_line": 0},
                {"end_line": 90},
                {"file": "../fees.py"},
                {"file": "unknown.py"},
                {"symbol": "unrelated"},
                {"start_line": 2, "end_line": 3},
                {"quote": ""},
                {"statement": " "},
                {"terms": ["OPENAI_API_KEY=never-store"]},
                {"quote": "f"},
                {"kind": "test"},
                {"quote": "if"},
            ]
        ),
    ],
)
def test_invalid_output_is_not_knowledge(source, bad):
    with pytest.raises(ValueError):
        save(source, bad)
    assert not source[1].exists()
    assert not source[1].with_suffix(".facts.json").exists()


def test_inputs_include_numbered_source_and_require_non_fabricated_spans(source):
    ws, *_ = source
    entries = agents.build_refresh_module_swarm_v2("test-model", ws)
    prompt = entries[0][1][0][2].instructions
    assert "start_line" in prompt and "terms" in prompt
    assert "1|def collect(total):" in prompt
    assert "2|    if total > 10:" in prompt


def test_fact_sidecar_tampering_is_rejected(source):
    save(source, {"claims": [fact()]})
    path = source[1]
    sidecar = path.with_suffix(".facts.json")
    record = json.loads(sidecar.read_text(encoding="utf-8"))
    record["document"]["claims"][0]["statement"] = "edited non-source statement"
    atomic_write_json(sidecar, record)
    assert not facts.validate_group_document(path)


def test_uncovered_source_file_is_not_a_complete_analysis(source):
    ws, path, group = source
    extra = "def refund(): return True\n"
    atomic_write_text(ws / "refund.py", extra)
    group.files.append(SimpleNamespace(rel_path="refund.py", content=extra))
    with pytest.raises(ValueError, match="refund.py"):
        save(source, {"claims": [fact()]})
    assert not path.exists()
