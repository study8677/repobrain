"""Integration and unit tests for living knowledge injection in rb-context."""

from __future__ import annotations

import json

import pytest

from repobrain_engine.hub.context_packing import _pack, _size
from repobrain_engine.hub.context_pipeline import query_context
from repobrain_engine.hub.living_knowledge import (
    LivingKnowledgeError,
    record_decision,
    record_pitfall,
)
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


def record_recurring(workspace, **fields):
    """Record the same pitfall twice, so it counts as recurring."""
    record_pitfall(workspace, **fields)
    return record_pitfall(workspace, **fields)


@pytest.fixture
def billing_repo(tmp_path, commit_workspace):
    repo = tmp_path / "billing"
    atomic_write_text(
        repo / "src/payments/refund.py",
        (
            "from decimal import Decimal\n\n"
            "def process_refund(order_id: str, amount: Decimal) -> dict:\n"
            "    return {'order_id': order_id, 'amount': amount}\n"
        ),
    )
    atomic_write_text(
        repo / "src/payments/retry.py",
        (
            "def retry_settlement(job_id: str) -> bool:\n"
            "    return True\n"
        ),
    )
    atomic_write_text(
        repo / "src/auth/jwt_guard.py",
        (
            "def verify_jwt_token(token: str) -> bool:\n"
            "    return bool(token)\n"
        ),
    )
    commit_workspace(repo)
    return repo


def test_workspace_without_living_knowledge_has_zero_payload_or_budget_shift(billing_repo):
    for schema in ("context.v1", "context.v2"):
        doc = query_context(billing_repo, anchors=["process_refund"], schema=schema)
        assert "living_knowledge" not in doc
        assert doc["evidence"]
        assert not (billing_repo / ".repobrain").exists()

    # Direct packer exact-budget contract remains unchanged when living_knowledge is absent.
    row = dict(text="x" * 402)
    packed = _pack(dict(matches=1), [row], [], [], 512)
    assert "living_knowledge" not in packed
    assert (packed["evidence"], packed["omitted"], _size(packed)) == ([row], 0, 512)


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
def test_query_hits_living_knowledge_by_path_symbol_english_and_chinese(billing_repo, schema):
    record_recurring(
        billing_repo,
        pitfall_id="refund-idempotency",
        title="Refund must require idempotency key",
        symptom="Duplicate refund requests double-credit customers when retried",
        prevention_rule="Always pass `idempotency_key` before calling `process_refund`",
        scope=["src/payments/"],
        anchors=[
            {
                "file": "src/payments/refund.py",
                "line": 3,
                "end_line": 4,
                "symbol": "process_refund",
                "quote": "def process_refund",
            }
        ],
        terms=["idempotency_key", "退款幂等"],
    )
    record_recurring(
        billing_repo,
        pitfall_id="zh-settlement-timeout",
        title="结算重试必须使用退避策略",
        symptom="高并发结算超时时立即重试会击穿下游网关",
        prevention_rule="在结算任务中必须启用指数退避重试并设置熔断上限",
        scope=["src/payments/retry.py"],
        terms=["结算超时", "退避重试"],
    )
    record_decision(
        billing_repo,
        decision_id="decimal-currency",
        title="Use Decimal for monetary amounts",
        decision="All billing calculations must use Decimal instead of binary float.",
        rationale="Binary floats introduce rounding drift on cents.",
        invariants=["Never coerce money amounts to float"],
        scope=["src/payments/"],
        anchors=[{"file": "src/payments/refund.py", "line": 1, "symbol": "Decimal"}],
    )
    # Distractor in unrelated module must not pollute billing queries.
    record_recurring(
        billing_repo,
        pitfall_id="auth-clock-skew",
        title="Allow JWT clock skew tolerance",
        symptom="Tokens fail validation across nodes with 2s clock drift",
        prevention_rule="Configure 30s leeway in `verify_jwt_token`",
        scope=["src/auth/"],
        anchors=[{"file": "src/auth/jwt_guard.py", "line": 1, "symbol": "verify_jwt_token"}],
        terms=["clock_skew"],
    )

    # 1. Path prefix via --file hint (no task/anchors)
    by_file = query_context(billing_repo, files=["src/payments/refund.py"], schema=schema)
    assert list(by_file.keys())[:2] == ["schema", "living_knowledge"]
    lk_file = by_file["living_knowledge"]
    assert lk_file["priority"] == "highest"
    assert "refund-idempotency" in [p["id"] for p in lk_file["pitfalls"]]
    assert "decimal-currency" in [d["id"] for d in lk_file["decisions"]]
    assert "auth-clock-skew" not in [p["id"] for p in lk_file["pitfalls"]]

    # 2. Path prefix mentioned directly in task text
    by_path_task = query_context(billing_repo, task="review src/payments/ before release", schema=schema)
    assert "refund-idempotency" in [p["id"] for p in by_path_task["living_knowledge"]["pitfalls"]]
    assert "decimal-currency" in [d["id"] for d in by_path_task["living_knowledge"]["decisions"]]
    assert "auth-clock-skew" not in [p["id"] for p in by_path_task["living_knowledge"]["pitfalls"]]

    # 3. Module / symbol match via anchor
    by_symbol = query_context(billing_repo, anchors=["process_refund"], schema=schema)
    assert "refund-idempotency" in [p["id"] for p in by_symbol["living_knowledge"]["pitfalls"]]
    assert "auth-clock-skew" not in [p["id"] for p in by_symbol["living_knowledge"]["pitfalls"]]

    # 4. English keyword match
    by_en = query_context(billing_repo, task="how to prevent duplicate refund idempotency issues", schema=schema)
    assert "refund-idempotency" in [p["id"] for p in by_en["living_knowledge"]["pitfalls"]]
    assert "auth-clock-skew" not in [p["id"] for p in by_en["living_knowledge"]["pitfalls"]]

    # 5. Chinese keyword match (even with zero code grep hits!)
    by_zh = query_context(billing_repo, task="高并发结算超时如何做退避重试？", schema=schema)
    assert by_zh["evidence"] == []
    assert list(by_zh.keys())[:2] == ["schema", "living_knowledge"]
    assert [p["id"] for p in by_zh["living_knowledge"]["pitfalls"]] == ["zh-settlement-timeout"]


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
def test_graduated_guardrail_outranks_active_pitfalls_and_survives_tight_budget(billing_repo, schema):
    # Create many code hits so code evidence alone would overflow the budget.
    atomic_write_text(
        billing_repo / "src/payments/bulk.py",
        "\n".join(f"process_refund('ord-{i}', amount)  # bulk call {i}" for i in range(120)) + "\n",
    )

    # First occurrence -> active; second occurrence -> auto-graduates to guardrail.
    record_pitfall(
        billing_repo,
        pitfall_id="forbid-float-money",
        title="Forbid float() in payment calculations",
        symptom="Using `float(` on monetary values loses cents",
        prevention_rule="Never use `float(` in payments; always use Decimal",
        scope=["src/payments/"],
        anchors=[{"file": "src/payments/refund.py", "line": 3, "symbol": "process_refund"}],
    )
    second = record_pitfall(
        billing_repo,
        pitfall_id="forbid-float-money",
        title="Forbid float() in payment calculations",
        symptom="Using `float(` on monetary values loses cents",
        prevention_rule="Never use `float(` in payments; always use Decimal",
        scope=["src/payments/"],
        anchors=[{"file": "src/payments/refund.py", "line": 3, "symbol": "process_refund"}],
    )
    assert second["status"] == "graduated_to_guardrail"

    # Also record a non-graduated active pitfall in the same scope.
    record_pitfall(
        billing_repo,
        pitfall_id="log-refund-trace",
        title="Log correlation id on refund",
        symptom="Missing trace id slows down support investigations",
        prevention_rule="Include trace_id in refund logs",
        scope=["src/payments/"],
        anchors=[{"file": "src/payments/refund.py", "line": 3, "symbol": "process_refund"}],
    )

    # Tight budget: cannot fit all 120+ code matches, yet graduated guardrail MUST survive at top.
    budget = 1400 if schema == "context.v1" else 1700
    doc = query_context(billing_repo, anchors=["process_refund"], schema=schema, budget=budget)
    assert _size(doc) <= budget
    assert list(doc.keys())[:2] == ["schema", "living_knowledge"]
    assert doc["omitted"] > 0

    lk = doc["living_knowledge"]
    assert lk["pitfalls"], "Graduated guardrail pitfall must be preserved under tight budget"
    top = lk["pitfalls"][0]
    assert top["id"] == "forbid-float-money"
    assert top["status"] == "graduated_to_guardrail"
    assert top["was_graduated"] is True
    assert top["tag"] == "[GUARDRAIL]"
    assert top["priority"] == "guardrail"
    assert top["guardrail"]["forbidden_regex"] == r"float\("
    assert any(g["id"] == "guardrail-forbid-float-money" for g in lk["guardrails"])


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
def test_rules_md_and_legacy_decisions_log_md_injection_and_rule_truncation(billing_repo, schema):
    atomic_write_text(
        billing_repo / ".repobrain/rules.md",
        "# Engineering Rules\n\n- Never bypass ledger double-entry checks.\n- Keep handlers idempotent.\n",
    )
    atomic_write_text(
        billing_repo / ".repobrain/decisions/log.md",
        (
            "## 2025-11-01 09:00:00 UTC\n\n"
            "**Decision:** Route all refund webhooks through the outbox relay table.\n\n"
            "**Rationale:** Prevents lost notifications when the broker restarts.\n"
        ),
    )

    doc = query_context(billing_repo, task="refund outbox webhook relay", schema=schema)
    lk = doc["living_knowledge"]
    assert len(lk["rules"]) == 1
    assert lk["rules"][0]["path"] == ".repobrain/rules.md"
    assert "ledger double-entry" in lk["rules"][0]["content"]
    assert lk["rules"][0]["truncated"] is False

    assert len(lk["decisions"]) == 1
    legacy_dec = lk["decisions"][0]
    assert legacy_dec["legacy"] is True
    assert legacy_dec["source"] == ".repobrain/decisions/log.md"
    assert "outbox relay" in legacy_dec["decision"]

    # Oversized rules.md must be truncated cleanly under a tight budget without failing.
    atomic_write_text(
        billing_repo / ".repobrain/rules.md",
        "# Rules\n" + ("- Always validate ledger invariants before commit.\n" * 150),
    )
    tight = query_context(
        billing_repo, anchors=["process_refund"], schema=schema, budget=2200
    )
    assert _size(tight) <= 2200
    assert tight["living_knowledge"]["rules"]
    assert tight["living_knowledge"]["rules"][0]["truncated"] is True
    # Code evidence still gets headroom on a >=2000 budget despite oversized rules.md.
    assert tight["evidence"]


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
def test_drift_and_expiry_warnings_are_explicitly_surfaced_never_active(billing_repo, schema):
    # 1. Record a graduated pitfall anchored to refund.py, then mutate refund.py to trigger drift.
    record_pitfall(
        billing_repo,
        pitfall_id="drifted-guardrail",
        title="Refund currency lock",
        symptom="Concurrent refund calls race without lock",
        prevention_rule="Never call `unsafe_refund(` without row lock",
        scope=["src/payments/"],
        anchors=[
            {
                "file": "src/payments/refund.py",
                "line": 3,
                "end_line": 4,
                "symbol": "process_refund",
                "quote": "def process_refund",
            }
        ],
        forbidden_regex=r"unsafe_refund\(",
    )
    # 2. Record an already-expired decision (past UTC date).
    record_decision(
        billing_repo,
        decision_id="expired-temp-flag",
        title="Temporary refund v1 bridge",
        decision="Keep legacy v1 refund bridge enabled during Q1 migration.",
        rationale="Short-term migration window.",
        scope=["src/payments/"],
        expires_at="2020-01-01",
        also_append_log_md=False,
    )
    # 3. Record a fresh recurring pitfall for ordering comparison.
    record_recurring(
        billing_repo,
        pitfall_id="fresh-active-pitfall",
        title="Validate refund currency code",
        symptom="Missing ISO currency causes gateway 400",
        prevention_rule="Validate 3-letter ISO currency before calling process_refund",
        scope=["src/payments/"],
    )

    # Modify the anchored file AFTER recording so anchor SHA-256 drifts.
    atomic_write_text(
        billing_repo / "src/payments/refund.py",
        (
            "from decimal import Decimal\n\n"
            "def process_refund(order_id: str, amount: Decimal, currency: str = 'USD') -> dict:\n"
            "    return {'order_id': order_id, 'amount': amount, 'currency': currency}\n"
        ),
    )

    doc = query_context(billing_repo, anchors=["process_refund"], schema=schema)
    lk = doc["living_knowledge"]

    # Fresh item MUST outrank drifted item.
    pitfall_ids = [p["id"] for p in lk["pitfalls"]]
    assert pitfall_ids == ["fresh-active-pitfall", "drifted-guardrail"]

    drifted = next(p for p in lk["pitfalls"] if p["id"] == "drifted-guardrail")
    assert drifted["status"] == "needs_review"
    assert drifted["base_status"] == "graduated_to_guardrail"
    assert drifted["was_graduated"] is True
    assert drifted["is_drifted"] is True
    assert drifted["is_fresh"] is False
    assert drifted["tag"] == "[NEEDS_REVIEW - SOURCE DRIFTED]"
    assert drifted["drift_reasons"]
    assert any("anchor changed" in reason for reason in drifted["drift_reasons"])

    expired = next(d for d in lk["decisions"] if d["id"] == "expired-temp-flag")
    assert expired["status"] == "expired"
    assert expired["is_expired"] is True
    assert expired["is_fresh"] is False
    assert expired["tag"] == "[EXPIRED]"
    assert expired["expires_at"] == "2020-01-01"

    # Explicit warnings MUST be surfaced in living_knowledge["warnings"] (and limitations in v2).
    assert any("[NEEDS_REVIEW]" in w and "drifted-guardrail" in w for w in lk["warnings"])
    assert any("[EXPIRED]" in w and "expired-temp-flag" in w for w in lk["warnings"])
    if schema == "context.v2":
        assert any("needs_review" in lim and "expired" in lim for lim in doc["limitations"])


def test_standalone_manual_guardrail_surfaces_on_matching_path(billing_repo):
    atomic_write_json(
        billing_repo / ".repobrain/guardrails.json",
        {
            "schema_version": 1,
            "guardrails": [
                {
                    "id": "manual-no-eval",
                    "pitfall_id": None,
                    "title": "Forbid eval in payments",
                    "forbidden_regex": r"\beval\(",
                    "scope_glob": ["src/payments/**"],
                    "exclude_glob": [],
                    "case_sensitive": True,
                    "message": "Never call eval() inside payments",
                    "ci_check_snippet": "rb check-guardrails --workspace .",
                    "source": "manual",
                }
            ],
        },
    )
    doc = query_context(billing_repo, files=["src/payments/refund.py"], schema="context.v2")
    lk = doc["living_knowledge"]
    assert [g["id"] for g in lk["guardrails"]] == ["manual-no-eval"]
    assert lk["guardrails"][0]["forbidden_regex"] == r"\beval\("


def test_v2_tight_budget_pagination_with_living_knowledge_and_cursor_invalidation(billing_repo):
    atomic_write_text(
        billing_repo / "src/payments/many.py",
        "\n".join(f"process_refund('o-{i}', amount)" for i in range(40)) + "\n",
    )
    record_pitfall(
        billing_repo,
        pitfall_id="guardrail-big",
        title="Always lock ledger row before process_refund",
        symptom="Concurrent refund requests corrupt balance when row lock is skipped",
        prevention_rule="Never call `process_refund_unlocked(` without transaction lock",
        scope=["src/payments/"],
        forbidden_regex=r"process_refund_unlocked\(",
    )

    # Budget big enough for living_knowledge shell + guardrail, tight enough that evidence spills to page 2.
    budget = 1450
    page1 = query_context(
        billing_repo, anchors=["process_refund"], schema="context.v2", budget=budget
    )
    assert _size(page1) <= budget
    assert page1["living_knowledge"]["pitfalls"][0]["id"] == "guardrail-big"
    cursor = page1["continuations"]["evidence"]

    # Advancing to page 2 must NOT repeat living_knowledge and must make forward progress on evidence.
    page2 = query_context(
        billing_repo,
        anchors=["process_refund"],
        schema="context.v2",
        budget=budget,
        cursor=cursor,
    )
    assert _size(page2) <= budget
    assert "living_knowledge" not in page2
    assert page2["evidence"]

    # Mutating living knowledge invalidates the continuation cursor.
    atomic_write_text(billing_repo / ".repobrain/rules.md", "# Updated rules\n")
    with pytest.raises(ValueError, match="continuation"):
        query_context(
            billing_repo,
            anchors=["process_refund"],
            schema="context.v2",
            budget=budget,
            cursor=cursor,
        )


def test_project_mode_respects_repo_scope_and_loads_project_level_rules(tmp_path, commit_workspace):
    for name, src in (
        ("api", "def issue_refund():\n    return 'ok'\n"),
        ("worker", "def settle_batch():\n    return 'ok'\n"),
    ):
        atomic_write_text(tmp_path / name / "main.py", src)
        commit_workspace(tmp_path / name)
    atomic_write_json(
        tmp_path / ".repobrain/project.json",
        {"project": "shop", "members": [{"id": "api", "root": "api"}, {"id": "worker", "root": "worker"}]},
    )
    atomic_write_text(tmp_path / ".repobrain/rules.md", "# Project-wide rule: UTC timestamps only.\n")
    record_recurring(
        tmp_path / "api",
        pitfall_id="api-refund-pitfall",
        title="API refund lock required",
        symptom="Double refund on api",
        prevention_rule="Lock order row in `issue_refund`",
        scope=["main.py"],
    )
    record_recurring(
        tmp_path / "worker",
        pitfall_id="worker-only-pitfall",
        title="Worker batch chunk size",
        symptom="OOM on large batches",
        prevention_rule="Chunk `settle_batch` to 500 items",
        scope=["main.py"],
    )

    # Scoped to api only: sees api pitfall + project rules, NOT worker pitfall.
    api_doc = query_context(tmp_path, anchors=["issue_refund"], repos=["api"], schema="context.v2")
    lk = api_doc["living_knowledge"]
    assert [p["id"] for p in lk["pitfalls"]] == ["api-refund-pitfall"]
    assert lk["pitfalls"][0]["repo"] == "api"
    assert any(r["repo"] == "project" and "UTC timestamps" in r["content"] for r in lk["rules"])
    assert "worker-only-pitfall" not in json.dumps(api_doc)


def test_malformed_living_knowledge_store_raises_explicit_error(billing_repo):
    atomic_write_text(billing_repo / ".repobrain/pitfalls.jsonl", "{broken json\n")
    with pytest.raises(LivingKnowledgeError):
        query_context(billing_repo, anchors=["process_refund"], schema="context.v2")


def _seed_ranking_example(repo, prefix):
    """Five one-offs that match the task better than two recurring, not graduated pitfalls."""
    for index in range(5):
        record_pitfall(
            repo,
            pitfall_id=f"{prefix}-once-{index}",
            title=f"Refund ledger lock timeout case {index}",
            symptom=f"refund ledger lock timeout variant {index}",
            prevention_rule="Check the refund ledger lock timeout",
            scope=["main.py"],
            terms=["refund", "ledger", "lock", "timeout"],
        )
    for index in range(2):
        record_recurring(
            repo,
            pitfall_id=f"{prefix}-again-{index}",
            title=f"Refund rounding {index}",
            symptom=f"cents lost in case {index}",
            prevention_rule="Round refunds once",
            scope=["main.py"],
        )
    store = repo / ".repobrain/pitfalls.jsonl"
    records = [json.loads(line) for line in store.read_text(encoding="utf-8").splitlines()]
    for record in records:
        record.update(status="active", guardrail=None)
    atomic_write_text(store, "".join(json.dumps(r) + "\n" for r in records))
    (repo / ".repobrain/guardrails.json").unlink(missing_ok=True)
    return store


TASK = "refund ledger lock timeout in main.py"


@pytest.fixture
def shop_project(tmp_path, commit_workspace):
    for name in ("api", "worker"):
        atomic_write_text(tmp_path / name / "main.py", "def refund():\n    return 'ok'\n")
        commit_workspace(tmp_path / name)
    atomic_write_json(
        tmp_path / ".repobrain/project.json",
        {"project": "shop", "members": [{"id": n, "root": n} for n in ("api", "worker")]},
    )
    return tmp_path


@pytest.mark.parametrize("schema", ["context.v1", "context.v2"])
def test_one_off_pitfalls_do_not_displace_recurring_ones(shop_project, schema):
    api = shop_project / "api"
    store = _seed_ranking_example(api, "api")
    before = store.read_bytes()

    single = query_context(api, task=TASK, schema=schema)["living_knowledge"]
    assert [p["id"] for p in single["pitfalls"]] == ["api-again-0", "api-again-1"]
    assert all(p["recurrence_count"] == 2 for p in single["pitfalls"])
    assert store.read_bytes() == before, "one-offs stay stored for a later recurrence"


def test_recurring_pitfalls_are_limited_across_repositories(shop_project):
    for name in ("api", "worker"):
        _seed_ranking_example(shop_project / name, name)

    first = query_context(shop_project, task=TASK, schema="context.v2")
    pitfalls = first["living_knowledge"]["pitfalls"]
    assert [(p["repo"], p["id"]) for p in pitfalls] == [
        ("api", "api-again-0"),
        ("api", "api-again-1"),
        ("worker", "worker-again-0"),
    ]
    assert first["evidence"]
    again = query_context(shop_project, task=TASK, schema="context.v2")
    assert again["living_knowledge"] == first["living_knowledge"]


def test_only_one_off_pitfalls_leave_no_living_knowledge(billing_repo):
    record_pitfall(
        billing_repo,
        title="Refund trace id",
        symptom="process_refund logs miss the trace id",
        prevention_rule="Log trace_id in process_refund",
        scope=["src/payments/"],
    )
    doc = query_context(billing_repo, anchors=["process_refund"], schema="context.v2")
    assert "living_knowledge" not in doc
    assert doc["evidence"]


def test_authorized_guardrails_do_not_count_towards_the_pitfall_limit(shop_project):
    for name in ("api", "worker"):
        for index in range(3):
            record_pitfall(
                shop_project / name,
                pitfall_id=f"{name}-explicit-{index}",
                title=f"Forbidden refund helper {index}",
                symptom=f"helper {index} skips the ledger",
                prevention_rule=f"Never call helper {index}",
                scope=["main.py"],
                forbidden_regex=rf"unsafe_{index}\(",
            )
            record_recurring(
                shop_project / name,
                pitfall_id=f"{name}-reminder-{index}",
                title=f"Recurring mistake {index}",
                symptom=f"wrong total in report {index}",
                prevention_rule=f"Recompute report {index}",
                scope=["main.py"],
            )

    doc = query_context(shop_project, task="refund in main.py", schema="context.v2", budget=20000)
    lk = doc["living_knowledge"]
    explicit = {(n, f"{n}-explicit-{i}") for n in ("api", "worker") for i in range(3)}
    authorized = [p for p in lk["pitfalls"] if (p["repo"], p["id"]) in explicit]
    reminders = [p for p in lk["pitfalls"] if (p["repo"], p["id"]) not in explicit]

    # Every authorized guardrail is kept, with its pitfall, and only those are enforced.
    assert len(authorized) == len(explicit)
    assert {p["guardrail"]["source"] for p in authorized} == {"explicit"}
    assert {(g["repo"], g["id"]) for g in lk["guardrails"]} == {
        (p["repo"], p["guardrail"]["id"]) for p in authorized
    }
    # Plain-prose reminders fill the limit and carry no guardrail.
    assert len(reminders) == 3
    assert all(p["recurrence_count"] == 2 and "guardrail" not in p for p in reminders)


def test_derived_guardrails_follow_their_pitfall_out_of_the_limit(shop_project):
    for name in ("api", "worker"):
        for index in range(3):
            record = record_recurring(
                shop_project / name,
                pitfall_id=f"{name}-derived-{index}",
                title=f"Recurring mistake {index}",
                symptom=f"wrong total in report {index}",
                prevention_rule=f"Never use `legacy_total_{index}()`",
                scope=["main.py"],
            )
            assert record["guardrail"]["source"] == "derived"

    doc = query_context(shop_project, task="refund in main.py", schema="context.v2", budget=20000)
    lk = doc["living_knowledge"]
    assert len(lk["pitfalls"]) == 3
    assert {(g["repo"], g["id"]) for g in lk["guardrails"]} == {
        (p["repo"], p["guardrail"]["id"]) for p in lk["pitfalls"]
    }


def test_omitted_one_off_pitfall_keeps_its_freshness_warning(billing_repo):
    record_pitfall(
        billing_repo,
        pitfall_id="expired-once",
        title="Refund bridge workaround",
        symptom="process_refund needs the bridge",
        prevention_rule="Keep the bridge on",
        scope=["src/payments/"],
        expires_at="2020-01-01",
    )
    lk = query_context(billing_repo, anchors=["process_refund"], schema="context.v2")["living_knowledge"]
    assert lk["pitfalls"] == []
    assert any("[EXPIRED]" in w and "expired-once" in w for w in lk["warnings"])
