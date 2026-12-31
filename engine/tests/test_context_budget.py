"""First-page context.v2 selection and complete evidence budgets."""

import pytest
from repobrain_engine.hub.context_evidence import EvidenceSet
from repobrain_engine.hub.context_index import Checkout
from repobrain_engine.hub.context_packing import _size
from repobrain_engine.hub.context_pipeline import query_context
from repobrain_engine.hub.context_response import Page, pack_task
from repobrain_engine.hub.living_knowledge import (
    query_living_knowledge,
    record_decision,
    record_pitfall,
)
from repobrain_engine.hub.storage import atomic_write_text


@pytest.fixture
def payments(tmp_path, commit_workspace):
    roots = [tmp_path / name for name in ("api", "web")]
    for root in roots:
        atomic_write_text(root / "pay.py", "def refund(x):\n    return cents(x)\n")
        commit_workspace(root)
        for i in range(5):
            record_pitfall(
                root, pitfall_id=f"a{i}", title="refund cents", symptom="loss",
                prevention_rule="check", scope=["pay.py"],
                anchors=[{"file": "pay.py", "symbol": "refund"}],
            )
        for i in range(2):
            for _ in range(2):
                record_pitfall(
                    root, pitfall_id=f"z{i}", title="payment math", symptom="rounding",
                    prevention_rule="Round once", scope=["pay.py"], anchors=["pay.py"],
                )
    return roots


def _page(roots, task="refund cents", **options):
    return query_context(
        roots, task=task, files=[f"{root.name}:pay.py" for root in roots],
        schema="context.v2", **options,
    )


@pytest.mark.parametrize("task", ["refund cents", "refund 退款金额如何取整？"])
def test_default_two_root_page_keeps_recurring_lessons_and_both_definitions(payments, task):
    full = query_living_knowledge(payments[0], "refund cents", paths=["pay.py"], max_pitfalls=10)
    assert [p["score"] for p in full["pitfalls"]] == [46] * 5 + [40] * 2
    page = _page(payments, task)
    lessons = page["living_knowledge"]["pitfalls"]
    assert _size(page) <= 6000
    assert [(p["repo"], p["id"]) for p in lessons] == [("api", "z0"), ("api", "z1"), ("web", "z0")]
    assert all(p["is_fresh"] and p["recurrence_count"] == 2 for p in lessons)
    assert page["matches"] == len(page["evidence"]) == 2
    assert {row["repo"] for row in page["evidence"]} == {"api", "web"}
    assert all("return cents(x)" in row["text"] for row in page["evidence"])


@pytest.mark.parametrize("budget", [2000, 3500])
def test_reminders_and_long_rules_cannot_displace_first_unit(payments, budget):
    for root in payments:
        atomic_write_text(root / ".repobrain/rules.md", "注意金额精度。\n" * 800)
        for i in range(4):
            record_decision(
                root, decision_id=f"d{i}", decision=f"Round once {i}", rationale="Precision",
                scope=["pay.py"], also_append_log_md=False,
            )
    page = _page(payments, budget=budget)
    assert _size(page) <= budget
    assert page["living_knowledge"]["omitted"] > 0
    assert page["evidence"]
    rows = page["evidence"]
    assert all(row["text"] == "def refund(x):\n    return cents(x)" for row in rows)
    assert {r["repo"] for r in rows} <= {repo["id"] for repo in page["repos"]}
    if page["omitted"]:
        more = _page(payments, budget=budget, cursor=page["continuations"]["evidence"])
        assert "living_knowledge" not in more
        assert {row["repo"] for row in rows + more["evidence"]} == {"api", "web"}


def test_confidence_tiebreak_precedes_local_and_global_limits(payments):
    root = payments[1]
    for i in range(2, 5):
        for _ in range(3 if i == 4 else 2):
            record_pitfall(
                root, pitfall_id=f"z{i}", title="payment math", symptom="rounding",
                prevention_rule="Round once", scope=["pay.py"], anchors=["pay.py"],
            )
    lessons = _page(payments)["living_knowledge"]["pitfalls"]
    assert [(p["repo"], p["id"]) for p in lessons] == [("web", "z4"), ("api", "z0"), ("api", "z1")]


def test_stale_diagnostics_survive_filter_and_scope_exclusions(payments):
    root = payments[0]
    for _ in range(2):
        record_pitfall(
            root, pitfall_id="obsolete", title="refund cents", symptom="old",
            prevention_rule="Old advice", scope=["pay.py"], expires_at="2000-01-01",
        )
    record_pitfall(
        root, pitfall_id="excluded", title="refund cents", symptom="old",
        prevention_rule="Never round", scope=["pay.py"], forbidden_regex="round",
        scope_glob=["**"], exclude_glob=["pay.py"],
    )
    lk = _page([root])["living_knowledge"]
    assert [p["id"] for p in lk["pitfalls"]] == ["z0", "z1"]
    assert not lk["guardrails"]
    assert any("[EXPIRED]" in warning and "obsolete" in warning for warning in lk["warnings"])


def test_complete_relationship_and_metadata_fit_before_optional_text():
    states = [{"id": repo, "state": "live", "head": "a" * 40} for repo in ["api", "web"]]
    items = [
        {"repo": repo, "path": "pay.py", "kind": "source", "text": "x" * 380}
        for repo in ("web", "api")
    ]
    result = EvidenceSet(items, links=[{"source": 1, "target": 0}])
    living = {"rules": [{"content": "refund " * 600, "path": "rules.md"}]}
    page = pack_task(states, result, page=Page("test"), budget=2000, living_knowledge=living)
    assert _size(page) <= 2000
    assert page["repos"] == states
    assert page["evidence"] == [items[1], items[0]]
    assert page["links"] == [{"source": 0, "target": 1}]
    assert not page["continuations"]


def test_later_unit_that_fits_with_policy_is_not_repeated(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "a.py", f"refund({'1' * 900})\n")
    atomic_write_text(tmp_path / "b.py", "refund(2)\n")
    commit_workspace(tmp_path)
    record_pitfall(
        tmp_path, title="Refund", symptom="loss", prevention_rule="Check first",
        forbidden_regex="legacy", scope_glob=["**"], exclude_glob=["tests/**"],
    )
    opts = {"schema": "context.v2", "anchors": ["refund"], "budget": 2100}
    first = query_context(tmp_path, **opts)
    assert _size(first) <= opts["budget"]
    assert [r["path"] for r in first["evidence"]] == ["b.py"]
    assert first["living_knowledge"]["pitfalls"][0]["guardrail"]["exclude_glob"] == ["tests/**"]
    more = query_context(tmp_path, **opts, cursor=first["continuations"]["evidence"])
    assert [r["path"] for r in more["evidence"]] == ["a.py"]
    assert "evidence" not in more["continuations"]


@pytest.mark.parametrize("served", [None, 1])
def test_final_unit_fits_exactly_without_provisional_cursors(served):
    states = [{"id": "api", "state": "live"}]
    items = [{"repo": "api", "path": "a.py", "kind": "source", "text": "x" * 300}]
    if served is not None:
        items.append({**items[0], "path": "b.py"})
    result = EvidenceSet(items)
    page = Page("test", is_continuation=True, served=served)
    complete = pack_task(states, result, page=page, budget=2000)
    assert complete["evidence"] == items[:1] and not complete["continuations"]
    assert pack_task(states, result, page=page, budget=_size(complete)) == complete


def test_policy_only_page_does_not_hash_unreturnable_lazy_hits(tmp_path):
    checkout = Checkout("api", tmp_path, "head", {"a.py"}, False, {}, False)
    checkout.matches["a.py"] = ["refund()"] * 300
    result = EvidenceSet(tail=[(checkout, "a.py", i) for i in range(1, 300, 3)])
    doc = pack_task(
        [checkout.metadata()], result, budget=800, page=Page("test"),
        living_knowledge={"rules": [{"content": "refund " * 500}]},
    )
    assert _size(doc) <= 800 and "evidence" in doc["continuations"]
    assert not doc["evidence"] and not checkout.digests


def test_windows_file_hints_respect_guardrail_exclusions(tmp_path, commit_workspace):
    atomic_write_text(tmp_path / "src/说明.py", "def refund(): pass\n")
    commit_workspace(tmp_path)
    record_pitfall(
        tmp_path, title="refund", symptom="loss", prevention_rule="Check first",
        forbidden_regex="legacy", scope_glob=["**"], exclude_glob=["src/说明.py"],
    )
    for hints in ({"files": [r".\src\说明.py"]}, {"task": r"请看src\说明.py:2 refund"}):
        doc = query_context(tmp_path, schema="context.v2", **hints)
        assert [item["path"] for item in doc["evidence"]] == ["src/说明.py"]
        assert "living_knowledge" not in doc


def test_policy_only_page_reports_gap_and_continues(payments):
    root = payments[0]
    record_pitfall(
        root, title="refund cents", symptom="loss", prevention_rule="Use Decimal",
        scope=["pay.py"], forbidden_regex="float", exclude_glob=["legacy/**"],
    )
    page = _page([root], budget=1200)
    assert _size(page) <= 1200
    assert not page["evidence"]
    assert any("policy" in gap for gap in page["limitations"])
    lk = page["living_knowledge"]
    assert lk["guardrails"][0]["enforced"]
    assert lk["pitfalls"][0]["guardrail"]["exclude_glob"] == ["legacy/**"]
    more = _page([root], budget=1200, cursor=page["continuations"]["evidence"])
    assert more["evidence"] and "living_knowledge" not in more


def test_repeated_expiry_diagnostics_include_count_and_store(payments):
    root = payments[0]
    for i in range(5):
        record_pitfall(
            root, pitfall_id=f"expired-{i}", title="refund cents", symptom="old",
            prevention_rule="Old advice", scope=["pay.py"], expires_at="2000-01-01",
        )
    page = _page([root], budget=2000)
    warning, = page["living_knowledge"]["warnings"]
    assert "[EXPIRED]" in warning and "5" in warning and ".repobrain/pitfalls.jsonl" in warning
    assert page["evidence"]
