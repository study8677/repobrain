from repobrain_engine.hub.context_knowledge import _score, _tokens
from repobrain_engine.hub.contracts import ModuleClaim


def score(symbol, task, statement="", anchors=()):
    claim = ModuleClaim(claim_id="example", claim_type="public_api", symbol=symbol, statement=statement)
    return _score(claim, task, _tokens(task), set(anchors))


def test_incidental_substring_does_not_outrank_the_matching_statement():
    task = "generate report"
    assert score("write_summary", task, "creates a report") > score("port", task, "binds sockets")
    assert score("port", "portable") == 0
    assert score("port", "report port: 8080") == score("port", "port: 8080") == 7


def test_literal_matching_preserves_symbols_anchors_and_chinese_phrases():
    assert score("write_summary", "call write_summary()") == 15
    assert score("port", "report", anchors={"port"}) == 100
    assert score("\u62a5\u544a", "\u751f\u6210\u62a5\u544a\u6587\u4ef6") == 5


def test_project_and_checkout_knowledge_preserve_confidence_and_provenance(tmp_path):
    import json
    from types import SimpleNamespace

    from repobrain_engine.hub.context_evidence import EvidenceSet
    from repobrain_engine.hub.context_knowledge import collect_living_knowledge
    from repobrain_engine.hub.living_knowledge import record_decision, record_pitfall
    from repobrain_engine.hub.storage import atomic_write_text

    repo = SimpleNamespace(name="api", root=tmp_path / "api")
    record_decision(tmp_path, decision="Project limits", rationale="Fairness",
                    scope=["api/src/pay/__init__.py"], also_append_log_md=False)
    record_pitfall(repo.root, title="Retry", symptom="Twice", prevention_rule="Use keys",
                   terms=["do_charge"], scope=["pay.refund"])
    # Only recurring pitfalls reach the context.
    store = repo.root / ".repobrain/pitfalls.jsonl"
    record = json.loads(store.read_text(encoding="utf-8"))
    atomic_write_text(store, json.dumps({**record, "recurrence_count": 2}) + "\n")
    result = collect_living_knowledge(
        {"api": repo}, task="Review ./src/pay/refund.py", anchors=["../outside", "src"],
        terms=[], selected={("api", "src/pay/__init__.py")}, project_root=tmp_path,
        result=EvidenceSet(items=[dict(repo="api", path="src/pay/refund.py", symbol="charge")],
                           claims=[dict(index=0, symbol="do_charge")], tail=[(repo, "a.py", 1)]),
        discovered_symbols={"api": ["", "do_charge"]},
    )
    decision, = result["decisions"]
    pitfall, = result["pitfalls"]
    assert decision["repo"] == "project" and pitfall["repo"] == "api"
    assert "symbol:do_charge" in pitfall["match_reasons"]
    for item in (pitfall, decision):
        assert 0 < item["confidence"] <= 1 and item["decay_factor"] > 0
        assert item["promotion_reason"]
    assert pitfall["promotion_eligible"] and not decision["promotion_eligible"]


def test_context_retains_review_evidence_and_guardrail_scope(tmp_path):
    from types import SimpleNamespace

    from repobrain_engine.hub.context_evidence import EvidenceSet
    from repobrain_engine.hub.context_knowledge import collect_living_knowledge, living_knowledge_fingerprint_parts
    from repobrain_engine.hub.living_knowledge import record_decision, record_pitfall
    from repobrain_engine.hub.storage import atomic_write_text

    path = tmp_path / "pay.py"
    atomic_write_text(path, "process()")
    record_decision(tmp_path, decision="Record payments", rationale="Traceability", anchors=["pay.py"])
    record_pitfall(tmp_path, title="Retries", symptom="Duplicated", prevention_rule="Check keys",
                   root_cause="Missing key", expires_at="2099-01-01", anchors=["pay.py"],
                   forbidden_regex="duplicate", exclude_glob=["tests/**"])
    paths = living_knowledge_fingerprint_parts([tmp_path, tmp_path])
    assert len(paths) == len(set(paths)) == 4
    atomic_write_text(path, "changed()")
    result = collect_living_knowledge(
        {"app": SimpleNamespace(root=tmp_path)}, task="", anchors=[], terms=[],
        selected={("app", "pay.py")}, project_root=tmp_path.parent,
        result=EvidenceSet(items=[{"repo": "other"}]),
    )
    decision, = result["decisions"]
    pitfall, = result["pitfalls"]
    guardrail, = result["guardrails"]
    assert decision["drift"][0]["reason"] == "changed" and decision["drift_reasons"]
    assert pitfall["root_cause"] == "Missing key" and pitfall["expires_at"] == "2099-01-01"
    assert guardrail["repo"] == "app"
    assert guardrail["exclude_glob"] == pitfall["guardrail"]["exclude_glob"] == ["tests/**"]
