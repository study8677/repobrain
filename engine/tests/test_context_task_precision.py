"""Natural-language source ranking without published analysis or a known symbol."""

import pytest
from repobrain_engine.hub.context_pipeline import query_context
from repobrain_engine.hub.storage import atomic_write_text


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
@pytest.mark.parametrize(
    "task",
    [
        "fix living knowledge anchor drift",
        "livingKnowledge anchor_drift",
        "living_knowledge anchorDrift",
    ],
)
def test_finds_drift_definition_and_caller(tmp_path, commit_workspace, task, schema):
    atomic_write_text(
        tmp_path / "living_knowledge.py",
        "class Anchor: pass\n"
        "def _build_anchor(): pass\n"
        "def _inspect_anchor(anchor: Anchor) -> DriftDetail:\n"
        "    return check_digest(anchor)\n"
        "\n"
        "def verify_record_freshness(record):\n"
        "    drift = [_inspect_anchor(a) for a in record.anchors]\n"
        "    drift_reasons = summarize(drift)\n"
        "    return drift_reasons\n"
        "anchor_counts[drift.reason] += 1\n",
    )
    for i in range(16):
        atomic_write_text(
            tmp_path / f"decoy{i}.py",
            'raise ValueError("Unexpected knowledge: fix anchor")\n'
            "def fix(): pass\nclass Anchor: pass\n",
        )
    atomic_write_text(tmp_path / "tests/test_living_knowledge.py", "def testAnchorDrift(): pass\n")
    atomic_write_text(tmp_path / "notes.md", "fix living knowledge anchor drift\n")
    commit_workspace(tmp_path)
    doc = query_context(tmp_path, task=task, schema=schema, budget=2000)
    assert [(row["path"], row["lines"][0]) for row in doc["evidence"]] == [
        ("living_knowledge.py", 3),
        ("living_knowledge.py", 7),
    ]
    assert all("_inspect_anchor(" in row["text"] for row in doc["evidence"])


@pytest.mark.parametrize("task", ["HTTPClient retry policy", "http_client retryPolicy"])
def test_phrase_order_definitions_and_literal_anchor(tmp_path, commit_workspace, task):
    atomic_write_text(tmp_path / "client_http.ts", "function policyRetry() {}\n")
    atomic_write_text(tmp_path / "HTTPClient.ts", "export function retryPolicy() {}\n")
    atomic_write_text(tmp_path / "http_client.py", "retry_policy()\n")
    commit_workspace(tmp_path)
    rows = query_context(tmp_path, task=task)["evidence"]
    assert rows[0]["path"] == "HTTPClient.ts"
    exact = query_context(tmp_path, task=task, anchors=["retry_policy"])
    assert [row["path"] for row in exact["evidence"]] == ["http_client.py"]


def test_multiple_terms_reach_definition_across_naming_conventions(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "refund.py", "def issue_refund(): pass\n")
    atomic_write_text(tmp_path / "noise.py", "def issue(): pass\n" * 30)
    commit_workspace(tmp_path)
    rows = query_context(tmp_path, task="issueRefund")["evidence"]
    assert [row["path"] for row in rows] == ["refund.py"]


def test_repeated_and_overlapping_windows_are_skipped_in_both_directions(tmp_path, commit_workspace):
    atomic_write_text(
        tmp_path / "worker.py",
        "retry_policy()\n"
        "def retry_policy():\n"
        "    return 1\n\n"
        "retry_policy()\nother()\n\n"
        "retry_policy()\nother()\n\n",
    )
    commit_workspace(tmp_path)
    doc = query_context(tmp_path, task="retry policy")
    assert [row["lines"] for row in doc["evidence"]] == [[2, 4], [5, 7]]
    assert doc["matches"] == 2


def test_partial_matches_and_file_scope_remain_available(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "billing.py", "def submitPayment(): pass\n")
    atomic_write_text(tmp_path / "status.py", "def payment(): pass\n")
    commit_workspace(tmp_path)
    rows = query_context(tmp_path, task="submit payment", files=["status.py"])["evidence"]
    assert [row["path"] for row in rows] == ["status.py"]


def test_full_match_in_caller_keeps_unannotated_local_definition(tmp_path, commit_workspace):
    atomic_write_text(
        tmp_path / "shipment_queue.py",
        "def _load_parcel(key):\n"
        "    return store.get(key)\n\n"
        "def dispatch(key):\n"
        "    delivery = _load_parcel(key)\n"
        "    return delivery\n",
    )
    commit_workspace(tmp_path)
    rows = query_context(tmp_path, task="shipment queue parcel delivery")["evidence"]
    assert {row["lines"][0] for row in rows} == {1, 5}
