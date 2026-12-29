from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.storage import atomic_write_text

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
REPORT = {"title": "Retry overcharges", "symptom": "Retried payments charge customers twice",
              "root_cause": "Retries skip the idempotency key check",
              "prevention_rule": "Always validate idempotency keys"}
PARAPHRASE = {"title": "Duplicate billing", "symptom": "Double charges after retry",
                  "root_cause": "Missing checks for idempotency keys on retry",
                  "prevention_rule": "Check the request key before charging"}


def test_compatible_symbols_and_paraphrases(tmp_path):
    atomic_write_text(tmp_path / "pay.py", "refund capture")
    atomic_write_text(tmp_path / "other.py", "refund")

    def log(file, symbol, report):
        return lk.record_pitfall(tmp_path, scope=["billing"], anchors=[{"file": file, "symbol": symbol}],
                                 **report)

    first = log("pay.py", "refund", REPORT)
    second = log("pay.py", "refund", PARAPHRASE)
    assert first["id"] == second["id"]
    assert second["match_score"] >= lk.SIMILARITY_THRESHOLD
    assert "same file and symbol" in second["match_reason"]
    assert "trigram" in second["match_reason"]
    assert second["recurrence_count"] == 2
    for file, symbol in [("other.py", "refund"), ("pay.py", "capture")]:
        other = log(file, symbol, REPORT)
        assert other["id"] != first["id"] and other["recurrence_count"] == 1
        assert log(file, symbol, REPORT)["id"] == other["id"]
    unrelated = log("pay.py", "refund", {"title": "Worker timeout", "symptom": "Socket hangs",
                                               "prevention_rule": "Set read timeout"})
    assert unrelated["recurrence_count"] == 1
    assert len(lk.load_pitfalls(tmp_path)) == 4


def test_cjk_and_english_stemming(tmp_path):
    atomic_write_text(tmp_path / "pay.py", "refund")
    anchors = [{"file": "pay.py", "symbol": "refund"}]
    lk.record_pitfall(tmp_path, title="重复退款", symptom="请求超时后多次退款",
                      root_cause="重试没有检查 idempotency keys", prevention_rule="校验幂等键", anchors=anchors)
    merged = lk.record_pitfall(tmp_path, title="Duplicate refunds", symptom="退款被重复处理",
                                root_cause="重试时未检查 idempotency key", prevention_rule="先检查幂等键",
                                anchors=anchors)
    assert merged["recording"]["match"] == "similarity"
    assert merged["status"] == "advisory_reminder"
    assert not merged["promotion_eligible"] and not merged["recording"]["escalated"]


def test_half_life_and_recurrence_for_decisions_and_pitfalls(tmp_path):
    decision = {"decision": "Use queues", "rationale": "Backpressure"}
    first = lk.record_decision(tmp_path, **decision, now=NOW)
    repeat = lk.record_decision(tmp_path, **decision, now=NOW)
    assert repeat["confidence"] > first["confidence"] > 0
    assert not repeat["promotion_eligible"]
    lk.record_pitfall(tmp_path, **REPORT, now=NOW)
    fresh = lk.record_pitfall(tmp_path, **REPORT, now=NOW)
    result = lk.query_living_knowledge(tmp_path, now=NOW + timedelta(days=7), half_life_days=7)
    for key, item in [("decisions", repeat), ("pitfalls", fresh)]:
        view = result[key][0]
        assert view["decay_factor"] == 0.5
        assert view["confidence"] == item["confidence"] / 2
        assert not view["promotion_eligible"]
    assert result["pitfalls"][0]["promotion_reason"] == "low confidence"
    assert lk.load_pitfalls(tmp_path, now=NOW - timedelta(days=2))[0]["decay_factor"] == 1
    for invalid in [0, -1, float("inf"), float("nan")]:
        with pytest.raises(ValueError, match="half_life_days"):
            lk.record_decision(tmp_path, **decision, half_life_days=invalid)
    assert lk.load_decisions(tmp_path)[0]["recurrence_count"] == 2


def test_drift_requires_review_even_when_same_anchor_resubmitted(tmp_path):
    path = tmp_path / "pay.py"
    atomic_write_text(path, "refund")
    first = lk.record_pitfall(tmp_path, **REPORT, anchors=["pay.py"], now=NOW)
    atomic_write_text(path, "changed")
    blocked = lk.record_pitfall(tmp_path, **REPORT, anchors=["pay.py"], now=NOW)
    assert blocked["promotion_reason"] == "needs_review"
    assert blocked["confidence"] < first["confidence"]
    assert blocked["guardrail"] is None and not blocked["promotion_eligible"]
    assert not lk.load_guardrails(tmp_path)
    lk.rebaseline_anchors(tmp_path, first["id"], kind="pitfall", now=NOW)
    restored = lk.record_pitfall(tmp_path, **REPORT, anchors=["pay.py"], now=NOW)
    assert restored["is_fresh"] and restored["status"] == "advisory_reminder"
    assert not restored["was_graduated"]


def test_expiry_blocks_promotion(tmp_path):
    lk.record_pitfall(tmp_path, **REPORT, expires_at="2025-12-31", now=NOW)
    blocked = lk.record_pitfall(tmp_path, **REPORT, now=NOW)
    assert blocked["confidence"] == 0 and blocked["promotion_reason"] == "expired"
    assert not blocked["was_graduated"] and not lk.load_guardrails(tmp_path)


def test_concurrent_occurrences_and_guardrail_checks(tmp_path):
    atomic_write_text(tmp_path / "worker.py", "bad()")
    lk.record_pitfall(tmp_path, **REPORT, forbidden_regex=r"bad\(")

    def operation(index):
        if index % 2:
            return lk.record_pitfall(tmp_path, **REPORT)["recurrence_count"]
        check = lk.check_guardrails(tmp_path, target_paths=["worker.py"])
        assert check["status"] == "FAIL" and len(check["violations"]) == 1
        assert not check["warnings"]

    with ThreadPoolExecutor(max_workers=10) as pool:
        counts = list(pool.map(operation, range(80)))
    assert sorted(c for c in counts if c) == list(range(2, 42))
    pitfall, = lk.load_pitfalls(tmp_path)
    assert pitfall["recurrence_count"] == 41 and len(lk.load_guardrails(tmp_path)) == 1


@pytest.mark.parametrize("rule1, rule2", [
    ("Require currency code", "Reject nonpositive amounts"),
    ("Validate currency", "Validate amount"),
])
def test_shared_generic_cause_at_same_symbol_does_not_graduate(tmp_path, rule1, rule2):
    atomic_write_text(tmp_path / "pay.py", "def refund(): pass")
    common = {"root_cause": "Missing input validation on request payload",
                  "anchors": [{"file": "pay.py", "symbol": "refund"}]}
    first = lk.record_pitfall(tmp_path, title="Null currency crash", symptom="Missing currency crashes",
                              prevention_rule=rule1, **common)
    second = lk.record_pitfall(tmp_path, title="Negative amount accepted", symptom="Accepts negative amounts",
                               prevention_rule=rule2, **common)
    assert lk.pitfall_similarity(first, second) < lk.SIMILARITY_THRESHOLD
    assert first["id"] != second["id"] and second["recurrence_count"] == 1
    assert not lk.load_guardrails(tmp_path)


@pytest.mark.parametrize("fields", [
    ("死锁", "卡死", "加锁"), ("x", "a", "y"), ("あ", "か", "す"),
    ("오류", "실패", "잠금"), ("Łódź", "Żółć", "ąę"),
])
def test_identical_short_text_matches_its_suffixed_id(tmp_path, fields):
    report = dict(zip(("title", "symptom", "prevention_rule"), fields))
    assert lk.pitfall_similarity(report, report) == 1
    for file in ("one.py", "two.py"):
        atomic_write_text(tmp_path / file, "run")
        created = lk.record_pitfall(tmp_path, **report, anchors=[file])
    assert created["id"].endswith("-2")
    again = lk.record_pitfall(tmp_path, **report, anchors=["two.py"])
    assert again["id"] == created["id"] and again["recurrence_count"] == 2


@pytest.mark.parametrize("global_first", [True, False])
def test_exact_global_and_anchored_recurrence(tmp_path, global_first):
    atomic_write_text(tmp_path / "app.py", "run")
    first = lk.record_pitfall(tmp_path, **REPORT, anchors=[] if global_first else ["app.py"])
    again = lk.record_pitfall(tmp_path, **REPORT, anchors=["app.py"] if global_first else [])
    assert first["id"] == again["id"] and again["anchors"][0]["file"] == "app.py"


def test_glob_affinity_acronyms_and_inflections(tmp_path):
    first = lk.record_pitfall(tmp_path, scope=["src/**/*.py"], title="HTTPRequest retries",
                              symptom="Payment retries", prevention_rule="Check HTTPRequest keys")
    second = lk.record_pitfall(tmp_path, scope=["src/pay.py"], title="http_request retried",
                               symptom="Payment retried", prevention_rule="Check http_request keys")
    assert lk._features("HTTPRequest retries")[0] == lk._features("http_request retried")[0]
    assert first["id"] == second["id"] and second["recording"]["match"] == "similarity"


def test_raw_confidence_validation_and_utc_suffix(tmp_path):
    raw = {"updated_at": "2026-01-01T00:00:00z", "recurrence_count": 1}
    assert lk.verify_record_freshness(tmp_path, raw, now=NOW)["confidence"] == 0.65
    for invalid in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="recurrence_count"):
            lk.verify_record_freshness(tmp_path, dict(raw, recurrence_count=invalid))
    with pytest.raises(ValueError, match="half_life_days"):
        lk.verify_record_freshness(tmp_path, raw, half_life_days=True)


@pytest.mark.parametrize("expired", [True, False])
def test_blocked_explicit_guardrail_never_attached(tmp_path, expired):
    atomic_write_text(tmp_path / "pay.py", "before")
    lk.record_pitfall(tmp_path, **REPORT, now=NOW, anchors=["pay.py"],
                      expires_at="2025-12-31" if expired else None)
    if not expired:
        atomic_write_text(tmp_path / "pay.py", "after")
    blocked = lk.record_pitfall(tmp_path, **REPORT, now=NOW, forbidden_regex="bad")
    assert blocked["guardrail"] is None and not blocked["promotion_eligible"]
    assert lk.load_pitfalls(tmp_path, verify=False)[0]["guardrail"] is None
    assert not lk.load_guardrails(tmp_path)


@pytest.mark.parametrize("kind", ["pitfall", "decision"])
def test_rebaseline_refreshes_decay_and_backwards_clock_is_visible(tmp_path, kind):
    atomic_write_text(tmp_path / "pay.py", "before")
    record, args = ((lk.record_pitfall, REPORT) if kind == "pitfall"
                    else (lk.record_decision, {"decision": "Use queue", "rationale": "FIFO"}))
    first = record(tmp_path, **args, now=NOW, anchors=["pay.py"])
    atomic_write_text(tmp_path / "pay.py", "after")
    later = NOW + timedelta(days=90)
    reviewed = lk.rebaseline_anchors(tmp_path, first["id"], kind=kind, now=later)
    assert reviewed["decay_factor"] == 1 and reviewed["is_fresh"]
    for item in (record(tmp_path, **args, now=NOW - timedelta(days=1)),
                 lk.rebaseline_anchors(tmp_path, first["id"], kind=kind, now=NOW)):
        assert item["updated_at"] == later.isoformat()
        if kind == "pitfall":
            assert item["last_seen_at"] == later.isoformat()
    report = lk.diagnose_living_knowledge(tmp_path, now=NOW)
    assert report["status"] == "warning"
    assert report["clock_skew"][0]["id"] == first["id"]
    assert "updated_at" in report["clock_skew"][0]["fields"]


@pytest.mark.parametrize("legacy", [True, False])
def test_decision_upsert_keeps_one_current_result_without_rewriting_history(tmp_path, legacy):
    lk.record_decision(tmp_path, decision_id="d1", decision="Use SQLite", rationale="Simple", now=NOW)
    path = tmp_path / ".repobrain/decisions/log.md"
    if legacy:
        atomic_write_text(path, "## 2026-01-01\n**Decision:** Use SQLite\n**Rationale:** Simple\n")
    before = path.read_bytes()
    for text in (["Use SQLite"] if legacy else ["Use SQLite", "Use Postgres"]):
        lk.record_decision(tmp_path, decision_id="d1", decision=text, rationale="Simple and fast", now=NOW)
        decision, = lk.query_living_knowledge(tmp_path, now=NOW)["decisions"]
        assert decision["id"] == "d1" and decision["rationale"] == "Simple and fast"
        report = lk.diagnose_living_knowledge(tmp_path, now=NOW)
        assert report["status"] == "ok" and report["legacy"]["matched"] == 1
        assert path.read_bytes() == before


def test_symbol_bonus_counts_each_distinct_symbol_once(tmp_path):
    from repobrain_engine.hub.ask_context import _extract_question_symbols

    lk.record_pitfall(tmp_path, scope=["Parser", "Lexer"], now=NOW, **REPORT)
    for symbols in (["Parser"], ["Parser", "Parser"], ["Parser", "parser", "PARSER"]):
        result = lk.query_living_knowledge(tmp_path, symbols=symbols, now=NOW)
        pitfall, = result["pitfalls"]
        assert result["symbols"] == ["Parser"]
        assert pitfall["score"] == 30
        assert pitfall["match_reasons"] == ["symbol:Parser"]

    distinct = lk.query_living_knowledge(tmp_path, symbols=["Parser", "lexer"], now=NOW)
    assert distinct["pitfalls"][0]["score"] == 60
    assert distinct["pitfalls"][0]["match_reasons"] == ["symbol:Parser", "symbol:lexer"]

    extracted = _extract_question_symbols("Why do Parser, parser and PARSER disagree?")
    assert extracted == ["Why", "Parser", "disagree"]
    result = lk.query_living_knowledge(tmp_path, symbols=extracted, now=NOW)
    assert result["pitfalls"][0]["score"] == 30
