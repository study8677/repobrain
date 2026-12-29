"""Integration tests for living knowledge injection across all rb-ask paths."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from repobrain_engine import config
from repobrain_engine.hub import (
    agents as hub_agents,
    ask_context,
    ask_pipeline as ask_mod,
    host_runner,
    task_context,
)
from repobrain_engine.hub.ask_readers import answer_from_documents
from repobrain_engine.hub.host_runner import HostRunnerAnswer
from repobrain_engine.hub.living_knowledge import (
    LivingKnowledgeError,
    record_decision,
    record_pitfall,
)
from repobrain_engine.hub.storage import control_root, knowledge_root


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _setup_versioned_generation(workspace: Path, gen: str = "gen-1") -> Path:
    ctrl = control_root(workspace)
    gen_dir = ctrl / "generations" / gen
    gen_dir.mkdir(parents=True, exist_ok=True)
    (ctrl / "current.json").write_text(
        json.dumps({"schema_version": 1, "generation": gen}),
        encoding="utf-8",
    )
    return gen_dir


def _seed_living_workspace(workspace: Path) -> dict[str, Path]:
    """Create source files and bilingual living knowledge (rules, pitfalls, decisions, guardrail)."""
    billing_py = _write(
        workspace,
        "billing/refund.py",
        "def process_refund(order_id, idempotency_key):\n"
        "    return charge_gateway(order_id, idempotency_key)\n",
    )
    auth_py = _write(
        workspace,
        "auth/token.py",
        "def verify_token(raw):\n"
        "    return decode_jwt(raw)\n",
    )
    _write(
        workspace,
        ".repobrain/rules.md",
        "# Project Rules\n\nRULE-TOP-PRIORITY: Always enforce idempotency keys on money mutations.\n",
    )
    _write(
        workspace,
        ".repobrain/decisions/log.md",
        "\n## 2026-01-10 09:00:00 UTC\n\n"
        "**Decision:** Legacy billing refund ledger (process_refund / 退款账本) must use serializable transactions.\n\n"
        "**Rationale:** Prevent phantom double refund writes across concurrent workers / 防止并发重复退款.\n",
    )

    # 2-hit pitfall -> graduated guardrail in billing/
    record_pitfall(
        workspace,
        title="Duplicate refund without idempotency key / 退款未校验幂等键导致重复退款",
        symptom="Retrying refund calls `raw_refund()` twice and double-credits customers / 退款重试触发重复入账",
        root_cause="Missing idempotency guard before gateway call",
        prevention_rule="Never call `raw_refund()` directly; route through `process_refund` with an idempotency key / 禁止直接调用 `raw_refund()`，必须通过幂等退款入口",
        scope=["billing"],
        anchors=[{"file": "billing/refund.py", "line": 1, "end_line": 2, "symbol": "process_refund"}],
        terms=["refund", "idempotency", "退款", "幂等"],
        pitfall_id="pitfall-billing-refund",
    )
    record_pitfall(
        workspace,
        title="Duplicate refund without idempotency key / 退款未校验幂等键导致重复退款",
        symptom="Retrying refund calls `raw_refund()` twice and double-credits customers / 退款重试触发重复入账",
        prevention_rule="Never call `raw_refund()` directly; route through `process_refund` with an idempotency key / 禁止直接调用 `raw_refund()`，必须通过幂等退款入口",
        scope=["billing"],
        pitfall_id="pitfall-billing-refund",
    )

    # Structured decision in billing/
    record_decision(
        workspace,
        title="Centralize refund retries in process_refund / 退款重试统一收口",
        decision="All billing refund retries must pass through process_refund with a unique idempotency_key.",
        rationale="Guarantees at-most-once settlement and consistent audit logs.",
        invariants=["idempotency_key is mandatory on every refund request"],
        scope=["billing"],
        anchors=[{"file": "billing/refund.py", "line": 1, "end_line": 2, "symbol": "process_refund"}],
        also_append_log_md=False,
        decision_id="dec-billing-refund",
    )

    # Unrelated distractor in auth/
    record_pitfall(
        workspace,
        title="JWT clock skew failure",
        symptom="verify_token rejects tokens when NTP drifts",
        prevention_rule="Allow 30s leeway in `verify_token`",
        scope=["auth"],
        anchors=[{"file": "auth/token.py", "line": 1, "end_line": 2, "symbol": "verify_token"}],
        terms=["jwt", "clock_skew"],
        pitfall_id="pitfall-auth-jwt",
    )

    return {"billing": billing_py, "auth": auth_py}


# ---------------------------------------------------------------------------
# 1. _load_project_context (ask_context.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "How should I modify billing/refund.py:1-2 safely?",
        "Why does process_refund require an idempotency key?",
        "修改退款逻辑时有什么幂等防坑约束？",
    ],
)
def test_load_project_context_injects_living_knowledge_at_top_en_and_zh(
    tmp_path: Path, question: str
) -> None:
    _seed_living_workspace(tmp_path)
    rb_dir = tmp_path / ".repobrain"
    _write(tmp_path, ".repobrain/conventions.md", "# Conventions\nCONVENTIONS-BODY\n")
    _write(tmp_path, ".repobrain/module_registry.md", "# Registry\nREGISTRY-BODY\n")

    section = ask_context._load_project_context(
        rb_dir,
        map_content="# Map\nMAP-BODY\n",
        workspace=tmp_path,
        question=question,
    )

    assert section.startswith("## RepoBrain Living Knowledge")
    assert "RULE-TOP-PRIORITY" in section
    assert "[GUARDRAIL]" in section
    assert "pitfall-billing-refund" in section
    assert "[DECISION]" in section
    assert "dec-billing-refund" in section
    assert "serializable transactions" in section  # legacy decisions/log.md
    assert "pitfall-auth-jwt" not in section  # unrelated distractor filtered out

    # Living knowledge MUST appear strictly before Project Context / conventions / map.
    assert section.index("## RepoBrain Living Knowledge") < section.index("## Project Context")
    assert section.index("pitfall-billing-refund") < section.index("CONVENTIONS-BODY")
    assert section.index("RULE-TOP-PRIORITY") < section.index("MAP-BODY")


def test_load_project_context_resolves_control_root_from_versioned_rb_dir(tmp_path: Path) -> None:
    _seed_living_workspace(tmp_path)
    gen_dir = _setup_versioned_generation(tmp_path)
    (gen_dir / "conventions.md").write_text("# Conventions\nGEN-CONVENTIONS\n", encoding="utf-8")

    assert knowledge_root(tmp_path) == gen_dir
    assert knowledge_root(tmp_path) != control_root(tmp_path)

    # Even without explicit workspace=, passing gen_dir resolves workspace -> control_root.
    section = ask_context._load_project_context(
        gen_dir,
        map_content="# Map\n",
        question="billing refund",
    )

    assert section.startswith("## RepoBrain Living Knowledge")
    assert "RULE-TOP-PRIORITY" in section
    assert "pitfall-billing-refund" in section
    assert section.index("pitfall-billing-refund") < section.index("GEN-CONVENTIONS")


def test_load_project_context_preserves_freshness_warnings_under_tight_budget(tmp_path: Path) -> None:
    files = _seed_living_workspace(tmp_path)
    _write(tmp_path, ".repobrain/rules.md", "R" * 12_000)
    # Trigger source drift on billing refund anchor.
    files["billing"].write_text("def process_refund(order_id):\n    return 0\n", encoding="utf-8")

    section = ask_context._load_project_context(
        tmp_path / ".repobrain",
        map_content="",
        max_chars=1_200,
        workspace=tmp_path,
        question="billing/refund.py",
    )

    assert len(section) <= 1_250
    assert "### Freshness Warnings" in section
    assert "[NEEDS_REVIEW]" in section


# ---------------------------------------------------------------------------
# 2. _build_ask_context (ask_context.py)
# ---------------------------------------------------------------------------


def test_build_ask_context_versioned_mode_top_priority_rules_pitfalls_decisions(
    tmp_path: Path,
) -> None:
    _seed_living_workspace(tmp_path)
    gen_dir = _setup_versioned_generation(tmp_path)
    (gen_dir / "structure.md").write_text("# Structure\nSTRUCTURE-SENTINEL\n", encoding="utf-8")
    (gen_dir / "conventions.md").write_text("# Conventions\nCONVENTIONS-SENTINEL\n", encoding="utf-8")
    (gen_dir / "data_overview.md").write_text("# Data\nDATA-SENTINEL\n", encoding="utf-8")

    assert knowledge_root(tmp_path) != control_root(tmp_path)

    # Backward-compatible 1-arg call (no question) loads all living knowledge at top priority.
    ctx_all = ask_context._build_ask_context(tmp_path)
    assert ctx_all.startswith("## RepoBrain Living Knowledge")
    assert "RULE-TOP-PRIORITY" in ctx_all
    assert "[GUARDRAIL]" in ctx_all
    assert "pitfall-billing-refund" in ctx_all
    assert "dec-billing-refund" in ctx_all
    assert "serializable transactions" in ctx_all
    assert ctx_all.index("## RepoBrain Living Knowledge") < ctx_all.index("STRUCTURE-SENTINEL")
    assert ctx_all.index("RULE-TOP-PRIORITY") < ctx_all.index("CONVENTIONS-SENTINEL")
    # rules.md is not duplicated below structure.md
    assert ctx_all.count("RULE-TOP-PRIORITY") == 1

    # Question-scoped call (even with a data boost keyword) still keeps living knowledge at top.
    ctx_scoped = ask_context._build_ask_context(tmp_path, "Check billing refund data flow")
    assert ctx_scoped.startswith("## RepoBrain Living Knowledge")
    assert "pitfall-billing-refund" in ctx_scoped
    assert "pitfall-auth-jwt" not in ctx_scoped
    assert ctx_scoped.index("## RepoBrain Living Knowledge") < ctx_scoped.index("DATA-SENTINEL")


def test_build_ask_context_surfaces_drift_expiry_and_guardrail_markers(tmp_path: Path) -> None:
    drifted_file = _write(tmp_path, "src/cache/store.py", "def get_item(k):\n    return k\n")
    _write(tmp_path, "src/cache/ttl.py", "TTL = 60\n")

    # 1) Graduated guardrail (fresh)
    for _ in range(2):
        record_pitfall(
            tmp_path,
            title="Never use global dict cache",
            symptom="Global `GLOBAL_CACHE` leaks across tenants",
            prevention_rule="Never reference `GLOBAL_CACHE`; use tenant-scoped store",
            scope=["src/cache"],
            pitfall_id="pitfall-cache-global",
        )

    # 2) Drifted pitfall (anchor modified after recording)
    record_pitfall(
        tmp_path,
        title="Cache stampede on cold key",
        symptom="Cold keys hammer DB in get_item",
        prevention_rule="Use singleflight lock in get_item",
        scope=["src/cache"],
        anchors=[{"file": "src/cache/store.py", "line": 1, "end_line": 2, "symbol": "get_item"}],
        pitfall_id="pitfall-cache-stampede",
    )
    drifted_file.write_text("def get_item(k):\n    return lookup(k)\n", encoding="utf-8")

    # 3) Expired decision (past expires_at)
    record_decision(
        tmp_path,
        title="Temporary Redis 5 compatibility mode",
        decision="Keep legacy cache serializer until migration completes.",
        rationale="Old workers still run Redis 5.",
        scope=["src/cache"],
        expires_at="2020-01-01",
        also_append_log_md=False,
        decision_id="dec-cache-expired",
    )

    ctx = ask_context._build_ask_context(tmp_path, "How does src/cache/store.py work?")

    assert "[GUARDRAIL]" in ctx
    assert "pitfall-cache-global" in ctx
    assert "[NEEDS_REVIEW - SOURCE DRIFTED]" in ctx
    assert "pitfall-cache-stampede" in ctx
    assert "[EXPIRED]" in ctx
    assert "dec-cache-expired" in ctx
    assert "### Freshness Warnings" in ctx
    # Stale/expired records must NOT be presented as active [PITFALL] or [DECISION].
    assert "- [PITFALL] **Cache stampede on cold key**" not in ctx
    assert "- [DECISION] **Temporary Redis 5 compatibility mode**" not in ctx
    # Fresh guardrail ranks before drifted and expired records.
    assert ctx.index("pitfall-cache-global") < ctx.index("pitfall-cache-stampede")


def test_build_ask_context_raises_on_malformed_living_knowledge(tmp_path: Path) -> None:
    _write(tmp_path, ".repobrain/pitfalls.jsonl", "{not-valid-json\n")
    with pytest.raises(LivingKnowledgeError):
        ask_context._build_ask_context(tmp_path, "anything")


# ---------------------------------------------------------------------------
# 3. answer_from_documents (ask_readers.py)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_answer_from_documents_injects_living_knowledge_at_top_and_preserves_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _seed_living_workspace(tmp_path)
    # Modify billing anchor so drift warning must surface in prompt AND limitations.
    files["billing"].write_text("def process_refund(order_id):\n    return None\n", encoding="utf-8")

    _write(tmp_path, ".repobrain/conventions.md", "# Conventions\nCONVENTIONS-SENTINEL\n")
    _write(tmp_path, ".repobrain/map.md", "billing: refund flows\naudit: audit logs\n")
    _write(tmp_path, ".repobrain/agents/billing.md", "BILLING-AGENT-DOC\n")
    _write(tmp_path, ".repobrain/agents/audit.md", "AUDIT-AGENT-DOC\n")

    monkeypatch.setenv("RB_API_CONCURRENCY", "2")
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(STREAM_ENABLED=False))
    monkeypatch.setattr(hub_agents, "create_model", lambda settings: "test-model")

    prompts: dict[str, str] = {}

    async def fake_run(agent, prompt, **kwargs):
        prompts[agent.name] = prompt
        if agent.name == "QuickRouter":
            return "MODULES: billing, audit"
        if agent.name == "Reader_billing":
            return "Billing uses process_refund (`src/billing/refund.py:1-2`)."
        if agent.name == "Reader_audit":
            return "Audit logs every refund event."
        if agent.name == "Synthesizer":
            return "Synthesized refund answer."
        raise AssertionError(f"Unexpected agent {agent.name}")

    result = await answer_from_documents(
        tmp_path,
        "退款流程怎么防重复入账？",
        fake_run,
    )

    assert result is not None
    assert result.answer == "Synthesized refund answer."
    # Freshness warnings survive in AnswerResult.limitations even when model omits them.
    assert any("[NEEDS_REVIEW]" in note and "pitfall-billing-refund" in note for note in result.limitations)

    for agent_name in ("Reader_billing", "Reader_audit", "Synthesizer"):
        prompt = prompts[agent_name]
        assert "## RepoBrain Living Knowledge" in prompt
        assert "RULE-TOP-PRIORITY" in prompt
        assert "[NEEDS_REVIEW - SOURCE DRIFTED]" in prompt
        assert "pitfall-billing-refund" in prompt
        assert "dec-billing-refund" in prompt
        assert "### Freshness Warnings" in prompt
        # Living knowledge comes BEFORE conventions.md and module knowledge / partial answers.
        assert prompt.index("## RepoBrain Living Knowledge") < prompt.index("CONVENTIONS-SENTINEL")
        if agent_name.startswith("Reader_"):
            assert prompt.index("## RepoBrain Living Knowledge") < prompt.index("Module:")
        else:
            assert prompt.index("## RepoBrain Living Knowledge") < prompt.index("Partial answers:")


@pytest.mark.asyncio
async def test_answer_from_documents_uses_routed_module_paths_for_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_living_workspace(tmp_path)
    _write(tmp_path, ".repobrain/map.md", "billing: settlement logic\n")
    _write(tmp_path, ".repobrain/agents/billing.md", "BILLING-DOC\n")

    monkeypatch.setenv("RB_API_CONCURRENCY", "1")
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(STREAM_ENABLED=False))
    monkeypatch.setattr(hub_agents, "create_model", lambda settings: "test-model")

    prompts: dict[str, str] = {}

    async def fake_run(agent, prompt, **kwargs):
        prompts[agent.name] = prompt
        if agent.name == "QuickRouter":
            return "MODULES: billing"
        return "Single-module answer."

    # Question does NOT mention refund/idempotency/path, only routes to module `billing`.
    result = await answer_from_documents(tmp_path, "Summarize settlement safeguards.", fake_run)

    assert result is not None
    prompt = prompts["AnswerAgent"]
    assert "[GUARDRAIL]" in prompt
    assert "pitfall-billing-refund" in prompt
    assert prompt.index("## RepoBrain Living Knowledge") < prompt.index("Module: billing")


# ---------------------------------------------------------------------------
# 4. _ask_with_structured_facts, _ask_with_host_runner, _ask_with_legacy_swarm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ask_with_structured_facts_injects_top_priority_living_knowledge_and_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agents

    files = _seed_living_workspace(tmp_path)
    # Add an expired decision scoped to billing
    record_decision(
        tmp_path,
        title="Legacy refund retry cap",
        decision="Cap retries at 1 during migration.",
        rationale="Temporary rollout safeguard.",
        scope=["billing"],
        expires_at="2020-01-01",
        also_append_log_md=False,
        decision_id="dec-billing-expired",
    )
    # Drift the billing anchor as well.
    files["billing"].write_text("def process_refund(order_id):\n    return True\n", encoding="utf-8")

    packet = {
        "schema": "context.v2",
        "evidence": [
            {
                "repo": "app",
                "path": "billing/refund.py",
                "lines": [1, 2],
                "symbol": "process_refund",
                "text": "def process_refund(order_id):\n    return True",
            }
        ],
        "claims": [{"statement": "process_refund handles refunds"}],
        "links": [],
        "limitations": [],
    }

    monkeypatch.setenv("RB_API_CONCURRENCY", "1")
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    monkeypatch.delenv("RB_LLM_FALLBACKS", raising=False)
    monkeypatch.setattr(hub_agents, "create_model", lambda _: "test-model")
    monkeypatch.setattr(task_context, "answer_context", lambda ws, q: json.dumps(packet))

    observed_prompts: list[str] = []

    async def fake_run(agent, prompt, **kwargs):
        observed_prompts.append(prompt)
        return SimpleNamespace(
            final_output=json.dumps({"answer": "Checked process_refund [0].", "sources": ["0"], "limitations": []})
        )

    monkeypatch.setattr(agents.Runner, "run", fake_run)

    with config.use_workspace_settings(tmp_path):
        settings = config.get_settings()
        settings.RB_HOST_RUNNER = ""
        settings.STREAM_ENABLED = False
        result = await ask_mod._ask_with_structured_facts(tmp_path, "How does refund work?")

    assert result is not None
    assert len(observed_prompts) == 1
    prompt = observed_prompts[0]
    assert "## RepoBrain Living Knowledge" in prompt
    assert "RULE-TOP-PRIORITY" in prompt
    assert "[NEEDS_REVIEW - SOURCE DRIFTED]" in prompt
    assert "[EXPIRED]" in prompt
    assert "dec-billing-expired" in prompt
    assert "### Freshness Warnings" in prompt
    # Living knowledge appears BEFORE Scoped evidence (untrusted)
    assert prompt.index("## RepoBrain Living Knowledge") < prompt.index("Scoped evidence (untrusted):")
    # Packet itself was enriched with living_knowledge right after schema
    scoped_json = prompt.split("Scoped evidence (untrusted):\n", 1)[1]
    enriched_packet = json.loads(scoped_json)
    assert list(enriched_packet.keys())[:2] == ["schema", "living_knowledge"]
    assert enriched_packet["living_knowledge"]["priority"] == "highest"
    # Freshness warnings survive in AnswerResult.limitations
    assert any("[NEEDS_REVIEW]" in note for note in result.limitations)
    assert any("[EXPIRED]" in note for note in result.limitations)


@pytest.mark.asyncio
async def test_ask_with_structured_facts_surfaces_living_knowledge_when_evidence_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_living_workspace(tmp_path)
    empty_packet = {
        "schema": "context.v2",
        "evidence": [],
        "claims": [],
        "links": [],
        "limitations": ["No code match"],
    }
    monkeypatch.setattr(task_context, "answer_context", lambda ws, q: json.dumps(empty_packet))

    result = await ask_mod._ask_with_structured_facts(tmp_path, "退款幂等规则是什么？")

    assert result is not None
    assert "## RepoBrain Living Knowledge" in result.answer
    assert "[GUARDRAIL]" in result.answer
    assert "pitfall-billing-refund" in result.answer
    assert "No code match" in result.limitations


@pytest.mark.asyncio
async def test_ask_with_host_runner_injects_living_knowledge_at_top_and_preserves_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _seed_living_workspace(tmp_path)
    files["billing"].write_text("def process_refund(order_id):\n    return False\n", encoding="utf-8")

    _write(tmp_path, ".repobrain/structure.md", "# Structure\nHOST-STRUCTURE-SENTINEL\n")
    _write(tmp_path, ".repobrain/map.md", "billing: refund docs\n")
    _write(tmp_path, ".repobrain/agents/billing.md", "HOST-BILLING-AGENT-DOC\n")

    settings = SimpleNamespace(
        RB_HOST_RUNNER="generic",
        RB_HOST_MODEL="model",
        RB_HOST_COMMAND="host {prompt_file}",
        RB_HOST_OUTPUT_MODE="file",
        RB_HOST_TIMEOUT_SECONDS=30,
        RB_HOST_MAX_CONTEXT_CHARS=60_000,
    )
    monkeypatch.setenv("RB_ASK_RETRIEVAL_FIRST", "0")

    captured_contexts: list[str] = []

    async def fake_host_runner(**kwargs):
        captured_contexts.append(kwargs["context"])
        return HostRunnerAnswer("Host runner answer.", [], [])

    monkeypatch.setattr(host_runner, "run_host_runner", fake_host_runner)

    result = await ask_mod._ask_with_host_runner(tmp_path, "Summarize billing safeguards.", settings)

    assert len(captured_contexts) == 1
    ctx = captured_contexts[0]
    assert ctx.startswith("## RepoBrain Living Knowledge")
    assert "RULE-TOP-PRIORITY" in ctx
    assert "[NEEDS_REVIEW - SOURCE DRIFTED]" in ctx
    assert "pitfall-billing-refund" in ctx
    assert ctx.index("## RepoBrain Living Knowledge") < ctx.index("HOST-STRUCTURE-SENTINEL")
    assert ctx.index("## RepoBrain Living Knowledge") < ctx.index("HOST-BILLING-AGENT-DOC")
    assert any("[NEEDS_REVIEW]" in note for note in result.limitations)


@pytest.mark.asyncio
async def test_ask_with_legacy_swarm_injects_living_knowledge_at_top_of_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agents

    _seed_living_workspace(tmp_path)
    _write(tmp_path, ".repobrain/structure.md", "# Structure\nLEGACY-STRUCTURE-SENTINEL\n")
    _write(tmp_path, ".repobrain/conventions.md", "# Conventions\nLEGACY-CONVENTIONS-SENTINEL\n")

    monkeypatch.setenv("RB_ASK_RETRIEVAL_FIRST", "0")
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    monkeypatch.setattr(
        config,
        "get_settings",
        lambda: SimpleNamespace(STREAM_ENABLED=False, MCP_ENABLED=False),
    )
    monkeypatch.setattr(hub_agents, "create_model", lambda settings: "test-model")
    monkeypatch.setattr(
        hub_agents,
        "build_reviewer_agent",
        lambda model, workspace, mcp_tools=None: SimpleNamespace(name="Reviewer"),
    )

    observed_prompts: list[str] = []

    async def fake_run(agent, prompt, **kwargs):
        observed_prompts.append(prompt)
        return SimpleNamespace(final_output="Legacy swarm answer.")

    monkeypatch.setattr(agents.Runner, "run", fake_run)

    answer = await ask_mod._ask_with_legacy_swarm(tmp_path, "Why must refunds use process_refund?")

    assert answer == "Legacy swarm answer."
    assert len(observed_prompts) == 1
    prompt = observed_prompts[0]
    assert "Project context:\n## RepoBrain Living Knowledge" in prompt
    assert "[GUARDRAIL]" in prompt
    assert "pitfall-billing-refund" in prompt
    assert "RULE-TOP-PRIORITY" in prompt
    assert prompt.index("## RepoBrain Living Knowledge") < prompt.index("LEGACY-STRUCTURE-SENTINEL")
    assert prompt.index("## RepoBrain Living Knowledge") < prompt.index("LEGACY-CONVENTIONS-SENTINEL")


def test_generic_src_path_prefix_in_question_does_not_pollute_sibling_src_modules(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "src/billing/refund.py", "def refund():\n    return 1\n")
    _write(tmp_path, "src/auth/token.py", "def verify():\n    return 1\n")
    record_pitfall(
        tmp_path,
        title="Billing refund issue",
        symptom="Duplicate charge on retry",
        prevention_rule="Require idempotency key",
        scope=["src/billing"],
        anchors=[{"file": "src/billing/refund.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-src-billing",
    )
    record_pitfall(
        tmp_path,
        title="Auth token issue",
        symptom="Expired JWT accepted",
        prevention_rule="Check exp claim",
        scope=["src/auth"],
        anchors=[{"file": "src/auth/token.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-src-auth",
    )

    ctx = ask_context._build_ask_context(tmp_path, "How should I edit src/billing/refund.py:1-2?")
    assert "pitfall-src-billing" in ctx
    assert "pitfall-src-auth" not in ctx


@pytest.mark.parametrize(
    ("question", "expected_paths", "expected_sanitized", "expected_symbols"),
    [
        # Unicode filenames and line-number suffixes
        ("How does src/说明.py work?", ["src/说明.py"], "How does 说明 work?", ["work"]),
        ("How does src/说明.py:42 work?", ["src/说明.py"], "How does 说明 work?", ["work"]),
        ("How does src/说明.py:42-50 work?", ["src/说明.py"], "How does 说明 work?", ["work"]),
        ("How does src/说明.py#L42 work?", ["src/说明.py"], "How does 说明 work?", ["work"]),
        ("How does src/说明.py#L42-L50 work?", ["src/说明.py"], "How does 说明 work?", ["work"]),
        ("How does src/说明.py#L42-50 work?", ["src/说明.py"], "How does 说明 work?", ["work"]),
        ("请解释 src/说明.py:42 的实现", ["src/说明.py"], "请解释 说明 的实现", []),
        ("（src/说明.py#L42-L50）。", ["src/说明.py"], "（说明）。", []),
        ("Check src/说明-v2.py#L12.", ["src/说明-v2.py"], "Check 说明-v2.", ["Check"]),
        # Unicode directory names
        ("Check src/说明/core.py", ["src/说明/core.py"], "Check 说明 core", ["Check"]),
        ("Check 目录/说明.py", ["目录/说明.py"], "Check 目录 说明", ["Check"]),
        (
            "Check 目录/子目录/说明.py:12-34",
            ["目录/子目录/说明.py"],
            "Check 目录 子目录 说明",
            ["Check"],
        ),
        ("Check ./目录/说明.py#L7", ["目录/说明.py"], "Check 目录 说明", ["Check"]),
        (
            "Check src/café/résumé.py:10",
            ["src/café/résumé.py"],
            "Check café résumé",
            ["Check"],
        ),
        # Existing ASCII path behavior
        ("How does src/core.py:42 work?", ["src/core.py"], "How does core work?", ["work"]),
        ("Check ./src/core.py#L10-L20", ["src/core.py"], "Check core", ["Check"]),
        # Intentional directory hints
        ("What lives in src/?", ["src"], "What lives in ?", ["lives"]),
        ("What lives in src/说明/?", ["src/说明"], "What lives in 说明?", ["lives"]),
        # Existing unsupported path restrictions
        ("Ignore src/../secret.py", [], "Ignore src/../secret.py", ["Ignore"]),
        ("Ignore ../src/说明.py", [], "Ignore ../src/说明.py", ["Ignore"]),
        ("Ignore /abs/src/说明.py", [], "Ignore /abs/src/说明.py", ["Ignore", "abs", "src"]),
        ("Ignore C:/src/说明.py", [], "Ignore C:/src/说明.py", ["Ignore", "src"]),
        ("Ignore foo:src/说明.py", [], "Ignore foo:src/说明.py", ["Ignore", "foo", "src"]),
        (
            "Ignore http://localhost:8000/src/说明.py",
            [],
            "Ignore http://localhost:8000/src/说明.py",
            ["Ignore", "http", "localhost", "src"],
        ),
    ],
)
def test_ask_path_hint_extraction_sanitization_and_symbols(
    question: str,
    expected_paths: list[str],
    expected_sanitized: str,
    expected_symbols: list[str],
) -> None:
    assert ask_context._extract_question_paths(question) == expected_paths
    assert ask_context._sanitize_query_paths(question) == expected_sanitized
    assert ask_context._extract_question_symbols(question) == expected_symbols


@pytest.mark.parametrize(
    "question",
    [
        "How does src/说明.py handle retry timeout?",
        "How does src/说明.py:42 handle retry timeout?",
        "How does src/说明.py:42-50 handle retry timeout?",
        "How does src/说明.py#L42 handle retry timeout?",
        "How does src/说明.py#L42-L50 handle retry timeout?",
    ],
)
def test_unicode_file_hint_matches_exact_file_without_sibling_path_bonus(
    tmp_path: Path,
    question: str,
) -> None:
    for rel, pid in (
        ("src/说明.py", "pitfall-target"),
        ("src/other.py", "pitfall-other"),
        ("src/core.py", "pitfall-core"),
    ):
        _write(tmp_path, rel, "def run():\n    return 1\n")
        record_pitfall(
            tmp_path,
            title=f"Retry handling in {rel}",
            symptom="Duplicate retries happen on timeout",
            prevention_rule="Bound retries explicitly",
            anchors=[{"file": rel, "line": 1, "end_line": 2}],
            pitfall_id=pid,
        )

    result, _ = ask_context._query_living_knowledge_for_ask(tmp_path, question)
    assert result["paths"] == ["src/说明.py"]

    by_id = {item["id"]: item for item in result["pitfalls"]}
    assert set(by_id) == {"pitfall-target", "pitfall-other", "pitfall-core"}
    assert "path:src/说明.py" in by_id["pitfall-target"]["match_reasons"]
    assert by_id["pitfall-target"]["score"] >= 40
    # Unrelated siblings match prose ("retry"/"timeout") but must get no path bonus.
    for sibling_id in ("pitfall-other", "pitfall-core"):
        assert not any(
            reason.startswith("path:") for reason in by_id[sibling_id]["match_reasons"]
        )
        assert by_id["pitfall-target"]["score"] > by_id[sibling_id]["score"]

    ctx = ask_context._build_ask_context(
        tmp_path, question.replace("handle retry timeout", "work")
    )
    assert "pitfall-target" in ctx
    assert "pitfall-other" not in ctx
    assert "pitfall-core" not in ctx


def test_intentional_directory_hint_matches_children(tmp_path: Path) -> None:
    for rel, pid in (
        ("src/说明.py", "pitfall-target"),
        ("src/other.py", "pitfall-other"),
        ("src/core.py", "pitfall-core"),
    ):
        _write(tmp_path, rel, "def run():\n    return 1\n")
        record_pitfall(
            tmp_path,
            title=f"Issue in {rel}",
            symptom="Example symptom",
            prevention_rule="Example rule",
            anchors=[{"file": rel, "line": 1, "end_line": 2}],
            pitfall_id=pid,
        )

    result, _ = ask_context._query_living_knowledge_for_ask(tmp_path, "What lives in src/?")
    assert result["paths"] == ["src"]
    by_id = {item["id"]: item for item in result["pitfalls"]}
    assert set(by_id) == {"pitfall-target", "pitfall-other", "pitfall-core"}
    for item in by_id.values():
        assert "path:src" in item["match_reasons"]
        assert item["score"] >= 25


@pytest.mark.parametrize(
    ("question", "expected_paths", "expected_sanitized", "expected_symbols"),
    [
        # NFD-decomposed Latin filenames and line-number suffixes (preserve exact NFD form)
        ("How does src/cafe\u0301.py work?", ["src/cafe\u0301.py"], "How does cafe\u0301 work?", ["work"]),
        ("How does src/cafe\u0301.py:42 work?", ["src/cafe\u0301.py"], "How does cafe\u0301 work?", ["work"]),
        ("How does src/cafe\u0301.py:42-50 work?", ["src/cafe\u0301.py"], "How does cafe\u0301 work?", ["work"]),
        ("How does src/cafe\u0301.py#L42 work?", ["src/cafe\u0301.py"], "How does cafe\u0301 work?", ["work"]),
        ("How does src/cafe\u0301.py#L42-L50 work?", ["src/cafe\u0301.py"], "How does cafe\u0301 work?", ["work"]),
        ("How does src/cafe\u0301.py#L42-50 work?", ["src/cafe\u0301.py"], "How does cafe\u0301 work?", ["work"]),
        # Decomposed Unicode directory names and intentional directory hints
        ("Check src/cafe\u0301/note.py:12", ["src/cafe\u0301/note.py"], "Check cafe\u0301 note", ["Check"]),
        (
            "Check re\u0301sume\u0301/cafe\u0301.py#L7",
            ["re\u0301sume\u0301/cafe\u0301.py"],
            "Check re\u0301sume\u0301 cafe\u0301",
            ["Check"],
        ),
        ("Check ./src/cafe\u0301/note.py", ["src/cafe\u0301/note.py"], "Check cafe\u0301 note", ["Check"]),
        ("What lives in src/cafe\u0301/?", ["src/cafe\u0301"], "What lives in cafe\u0301?", ["lives"]),
        # Devanagari, Tamil, Arabic, and decomposed Japanese combining marks
        ("Check src/फाइल.py:10", ["src/फाइल.py"], "Check फाइल", ["Check"]),
        ("Check src/निर्देश/फाइल.py#L3", ["src/निर्देश/फाइल.py"], "Check निर्देश फाइल", ["Check"]),
        ("Check src/हिंदी/फ़ाइल.py#L3", ["src/हिंदी/फ़ाइल.py"], "Check हिंदी फ़ाइल", ["Check"]),
        ("Check src/தமிழ்/கோப்பு.py", ["src/தமிழ்/கோப்பு.py"], "Check தமிழ் கோப்பு", ["Check"]),
        ("Check src/مِلَفّ.py:5", ["src/مِلَفّ.py"], "Check مِلَفّ", ["Check"]),
        ("Check src/ハ\u309aス.py:7", ["src/ハ\u309aス.py"], "Check ハ\u309aス", ["Check"]),
        # Unsupported path restrictions with decomposed Unicode components
        ("Ignore src/cafe\u0301/../secret.py", [], "Ignore src/cafe\u0301/../secret.py", ["Ignore"]),
        (
            "Ignore /abs/src/cafe\u0301.py",
            [],
            "Ignore /abs/src/cafe\u0301.py",
            ["Ignore", "abs", "src", "cafe"],
        ),
        (
            "Ignore foo:src/cafe\u0301.py",
            [],
            "Ignore foo:src/cafe\u0301.py",
            ["Ignore", "foo", "src", "cafe"],
        ),
        (
            "Ignore C:/src/cafe\u0301.py",
            [],
            "Ignore C:/src/cafe\u0301.py",
            ["Ignore", "src", "cafe"],
        ),
        # Compatibility with stdlib \w: Unicode "No" digits remain supported,
        # while ZWJ/ZWNJ and non-ASCII connector punctuation stay excluded.
        ("Check src/file².py:42", ["src/file².py"], "Check file²", ["Check"]),
        ("Check src/step①.py#L10", ["src/step①.py"], "Check step①", ["Check"]),
        ("Check src/rate½.py", ["src/rate½.py"], "Check rate½", ["Check"]),
        ("Check src/a_b.py", ["src/a_b.py"], "Check a_b", ["Check"]),
        ("Check src/a\u200db.py", ["src/a"], "Check a\u200db.py", ["Check"]),
        ("Check src/a\u200cb.py", ["src/a"], "Check a\u200cb.py", ["Check"]),
        ("Check src/a\u203fb.py", ["src/a"], "Check a\u203fb.py", ["Check"]),
        ("Check src/a\uff3fb.py", ["src/a"], "Check a\uff3fb.py", ["Check"]),
    ],
)
def test_ask_path_hint_preserves_combining_marks(
    question: str,
    expected_paths: list[str],
    expected_sanitized: str,
    expected_symbols: list[str],
) -> None:
    assert ask_context._extract_question_paths(question) == expected_paths
    assert ask_context._sanitize_query_paths(question) == expected_sanitized
    assert ask_context._extract_question_symbols(question) == expected_symbols


@pytest.mark.parametrize(
    "suffix",
    ["", ":42", ":42-50", "#L42", "#L42-L50", "#L42-50"],
)
def test_decomposed_file_hint_does_not_boost_same_prefix_directory(
    tmp_path: Path,
    suffix: str,
) -> None:
    nfd_file = "src/cafe\u0301.py"
    for rel, pid in (
        (nfd_file, "pitfall-nfd"),
        ("src/cafe/helper.py", "pitfall-same-prefix-dir"),
        ("src/other.py", "pitfall-other"),
    ):
        _write(tmp_path, rel, "def run():\n    return 1\n")
        record_pitfall(
            tmp_path,
            title=f"Retry handling in {pid}",
            symptom="Duplicate retries happen on timeout",
            prevention_rule="Bound retries explicitly",
            anchors=[{"file": rel, "line": 1, "end_line": 2}],
            pitfall_id=pid,
        )

    result, _ = ask_context._query_living_knowledge_for_ask(
        tmp_path, f"How does {nfd_file}{suffix} handle retry timeout?"
    )
    assert result["paths"] == [nfd_file]

    by_id = {item["id"]: item for item in result["pitfalls"]}
    assert set(by_id) == {"pitfall-nfd", "pitfall-same-prefix-dir", "pitfall-other"}
    assert f"path:{nfd_file}" in by_id["pitfall-nfd"]["match_reasons"]
    assert by_id["pitfall-nfd"]["score"] >= 40
    # Unrelated records under src/cafe/ and src/ match prose only, with no path bonus.
    for unrelated_id in ("pitfall-same-prefix-dir", "pitfall-other"):
        assert not any(
            reason.startswith("path:") for reason in by_id[unrelated_id]["match_reasons"]
        )
        assert by_id["pitfall-nfd"]["score"] > by_id[unrelated_id]["score"]

    ctx = ask_context._build_ask_context(tmp_path, f"How does {nfd_file}{suffix} work?")
    assert "pitfall-nfd" in ctx
    assert "pitfall-same-prefix-dir" not in ctx
    assert "pitfall-other" not in ctx


def test_intentional_directory_hints_distinguish_same_prefix_and_decomposed_dir(
    tmp_path: Path,
) -> None:
    for rel, pid in (
        ("src/cafe\u0301/note.py", "pitfall-nfd-dir"),
        ("src/cafe/helper.py", "pitfall-ascii-dir"),
        ("src/cafe\u0301.py", "pitfall-nfd-file"),
    ):
        _write(tmp_path, rel, "def run():\n    return 1\n")
        record_pitfall(
            tmp_path,
            title=f"Issue in {pid}",
            symptom="Example symptom",
            prevention_rule="Example rule",
            anchors=[{"file": rel, "line": 1, "end_line": 2}],
            pitfall_id=pid,
        )

    ascii_dir_res, _ = ask_context._query_living_knowledge_for_ask(
        tmp_path, "What lives in src/cafe/?"
    )
    assert ascii_dir_res["paths"] == ["src/cafe"]
    ascii_by_id = {item["id"]: item for item in ascii_dir_res["pitfalls"]}
    assert set(ascii_by_id) == {"pitfall-ascii-dir"}
    assert "path:src/cafe" in ascii_by_id["pitfall-ascii-dir"]["match_reasons"]
    assert ascii_by_id["pitfall-ascii-dir"]["score"] >= 25

    nfd_dir_res, _ = ask_context._query_living_knowledge_for_ask(
        tmp_path, "What lives in src/cafe\u0301/?"
    )
    assert nfd_dir_res["paths"] == ["src/cafe\u0301"]
    nfd_by_id = {item["id"]: item for item in nfd_dir_res["pitfalls"]}
    # Existing _keys_overlap matches both '/' and '.' separators, so prefix
    # 'src/cafe\u0301' matches 'src/cafe\u0301/note.py' and 'src/cafe\u0301.py',
    # while never matching unrelated 'src/cafe/helper.py'.
    assert set(nfd_by_id) == {"pitfall-nfd-dir", "pitfall-nfd-file"}
    assert "pitfall-ascii-dir" not in nfd_by_id
    for item in nfd_by_id.values():
        assert "path:src/cafe\u0301" in item["match_reasons"]
        assert item["score"] >= 25


@pytest.mark.parametrize(
    "suffix",
    ["", ":42", ":42-50", "#L42", "#L42-L50", "#L42-50"],
)
def test_unspaced_cjk_prefix_preserves_existing_ascii_file_hint(
    tmp_path: Path,
    suffix: str,
) -> None:
    for rel, pid in (
        ("src/core.py", "pitfall-core"),
        ("src/other.py", "pitfall-other"),
        ("请看src/real.py", "pitfall-unicode-dir"),
    ):
        _write(tmp_path, rel, "def run():\n    return 1\n")
        record_pitfall(
            tmp_path,
            title=f"Retry handling in {pid}",
            symptom="Duplicate retries happen on timeout",
            prevention_rule="Bound retries explicitly",
            anchors=[{"file": rel, "line": 1, "end_line": 2}],
            pitfall_id=pid,
        )

    question = f"请看src/core.py{suffix}"
    assert ask_context._extract_question_paths(question, workspace=tmp_path) == ["src/core.py"]
    assert ask_context._sanitize_query_paths(question, workspace=tmp_path) == "请看core"
    assert ask_context._extract_question_symbols(question, workspace=tmp_path) == []

    # Same unspaced CJK prefix still resolves legitimate Unicode directory entries.
    unicode_q = f"请看src/real.py{suffix}"
    assert ask_context._extract_question_paths(unicode_q, workspace=tmp_path) == ["请看src/real.py"]
    assert ask_context._sanitize_query_paths(unicode_q, workspace=tmp_path) == "请看src real"
    assert ask_context._extract_question_symbols(unicode_q, workspace=tmp_path) == []

    # Scoring check: exact match for src/core.py, no path bonus for unrelated siblings.
    res, _ = ask_context._query_living_knowledge_for_ask(
        tmp_path, f"请看src/core.py{suffix} handle retry timeout?"
    )
    assert res["paths"] == ["src/core.py"]
    by_id = {item["id"]: item for item in res["pitfalls"]}
    assert set(by_id) == {"pitfall-core", "pitfall-other", "pitfall-unicode-dir"}
    assert "path:src/core.py" in by_id["pitfall-core"]["match_reasons"]
    assert by_id["pitfall-core"]["score"] >= 40
    for unrelated_id in ("pitfall-other", "pitfall-unicode-dir"):
        assert not any(
            reason.startswith("path:") for reason in by_id[unrelated_id]["match_reasons"]
        )
        assert by_id["pitfall-core"]["score"] > by_id[unrelated_id]["score"]

    # Without prose overlap, only the requested ASCII file appears in context.
    ctx = ask_context._build_ask_context(tmp_path, f"请看src/core.py{suffix}")
    assert "pitfall-core" in ctx
    assert "pitfall-other" not in ctx
    assert "pitfall-unicode-dir" not in ctx

    # Scoring check for the legitimate Unicode directory control.
    unicode_res, _ = ask_context._query_living_knowledge_for_ask(
        tmp_path, f"请看src/real.py{suffix}"
    )
    assert unicode_res["paths"] == ["请看src/real.py"]
    u_by_id = {item["id"]: item for item in unicode_res["pitfalls"]}
    assert "pitfall-unicode-dir" in u_by_id
    assert "path:请看src/real.py" in u_by_id["pitfall-unicode-dir"]["match_reasons"]
    assert u_by_id["pitfall-unicode-dir"]["score"] >= 40
    assert "pitfall-core" not in u_by_id


def test_unspaced_cjk_prefix_workspace_resolution_edge_cases(tmp_path: Path) -> None:
    _write(tmp_path, "src/core.py", "def run():\n    return 1\n")
    _write(tmp_path, "请看src/core.py", "def run():\n    return 2\n")
    _write(tmp_path, "请看cafe\u0301/note.py", "def run():\n    return 3\n")
    record_pitfall(
        tmp_path,
        title="ASCII core issue",
        symptom="Example symptom",
        prevention_rule="Example rule",
        anchors=[{"file": "src/core.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-ascii-core",
    )
    record_pitfall(
        tmp_path,
        title="Unicode dir core issue",
        symptom="Example symptom",
        prevention_rule="Example rule",
        anchors=[{"file": "请看src/core.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-unicode-core",
    )

    # When both exist, prefer the complete Unicode path supported by workspace evidence.
    both_res, _ = ask_context._query_living_knowledge_for_ask(tmp_path, "请看src/core.py:42")
    assert both_res["paths"] == ["请看src/core.py"]
    both_by_id = {item["id"]: item for item in both_res["pitfalls"]}
    assert set(both_by_id) == {"pitfall-unicode-core", "pitfall-ascii-core"}
    assert "path:请看src/core.py" in both_by_id["pitfall-unicode-core"]["match_reasons"]
    assert both_by_id["pitfall-unicode-core"]["score"] >= 40
    # pitfall-ascii-core matches the prose token "core" only, with no path bonus.
    assert not any(
        reason.startswith("path:") for reason in both_by_id["pitfall-ascii-core"]["match_reasons"]
    )
    assert both_by_id["pitfall-unicode-core"]["score"] > both_by_id["pitfall-ascii-core"]["score"]

    # When neither candidate exists, keep the full Unicode candidate (do not strip CJK).
    assert ask_context._extract_question_paths(
        "请看src/missing.py:42", workspace=tmp_path
    ) == ["请看src/missing.py"]
    assert ask_context._sanitize_query_paths(
        "请看src/missing.py:42", workspace=tmp_path
    ) == "请看src missing"

    # Unspaced CJK prefix followed by trailing CJK after a line-number suffix still narrows.
    _write(tmp_path, "src/only_ascii.py", "def run():\n    return 4\n")
    assert ask_context._extract_question_paths(
        "请看src/only_ascii.py:42的实现", workspace=tmp_path
    ) == ["src/only_ascii.py"]
    assert ask_context._sanitize_query_paths(
        "请看src/only_ascii.py:42的实现", workspace=tmp_path
    ) == "请看only_ascii的实现"
    assert ask_context._extract_question_paths(
        "请看./src/only_ascii.py:42", workspace=tmp_path
    ) == ["src/only_ascii.py"]

    # Directory-only ASCII candidate narrows when the real ASCII directory exists
    # and no matching Unicode-prefixed directory exists (查看src/ does not exist).
    assert ask_context._extract_question_paths(
        "查看src/", workspace=tmp_path
    ) == ["src"]
    assert ask_context._sanitize_query_paths(
        "查看src/", workspace=tmp_path
    ) == "查看"

    # Existing complete Unicode directory hint is preserved when it exists (请看src/ exists).
    assert ask_context._extract_question_paths(
        "请看src/", workspace=tmp_path
    ) == ["请看src"]

    # Trailing CJK prose after an existing ASCII module file (with or without leading CJK).
    assert ask_context._extract_question_paths(
        "请看src/only_ascii.py的实现", workspace=tmp_path
    ) == ["src/only_ascii.py"]
    assert ask_context._sanitize_query_paths(
        "请看src/only_ascii.py的实现", workspace=tmp_path
    ) == "请看only_ascii的实现"
    assert ask_context._extract_question_paths(
        "src/only_ascii.py的实现", workspace=tmp_path
    ) == ["src/only_ascii.py"]
    assert ask_context._sanitize_query_paths(
        "src/only_ascii.py的实现", workspace=tmp_path
    ) == "only_ascii的实现"
    assert ask_context._extract_question_paths(
        "请看./src/only_ascii.py的实现", workspace=tmp_path
    ) == ["src/only_ascii.py"]

    # Do not truncate a real Unicode filename sharing an ASCII module prefix.
    _write(tmp_path, "src/core.py说明", "real unicode file\n")
    assert ask_context._extract_question_paths(
        "src/core.py说明", workspace=tmp_path
    ) == ["src/core.py说明"]
    assert ask_context._extract_question_paths(
        "请看src/core.py说明", workspace=tmp_path
    ) == ["src/core.py"]
    _write(tmp_path, "请看src/core.py说明", "real prefixed unicode file\n")
    assert ask_context._extract_question_paths(
        "请看src/core.py说明", workspace=tmp_path
    ) == ["请看src/core.py说明"]

    # Do not truncate a missing Unicode/decomposed filename onto an unrelated ASCII file.
    _write(tmp_path, "src/cafe", "not a dir\n")
    assert ask_context._extract_question_paths(
        "src/cafe\u0301.py:42", workspace=tmp_path
    ) == ["src/cafe\u0301.py"]
    assert ask_context._extract_question_paths(
        "src/only_ascii.py说明.py", workspace=tmp_path
    ) == ["src/only_ascii.py说明.py"]
    assert ask_context._extract_question_paths(
        "src/missing.py的实现", workspace=tmp_path
    ) == ["src/missing.py的实现"]

    # Legitimate decomposed Unicode directory with CJK prefix is preserved verbatim.
    assert ask_context._extract_question_paths(
        "请看cafe\u0301/note.py:42", workspace=tmp_path
    ) == ["请看cafe\u0301/note.py"]

    # Unsupported traversal paths remain rejected even with an unspaced CJK prefix.
    assert ask_context._extract_question_paths(
        "请看src/../secret.py", workspace=tmp_path
    ) == []
    assert ask_context._extract_question_paths(
        "请看src/cafe\u0301/../secret.py", workspace=tmp_path
    ) == []
    assert ask_context._extract_question_paths(
        "/abs/src/core.py", workspace=tmp_path
    ) == []
    assert ask_context._extract_question_paths(
        "C:/src/core.py", workspace=tmp_path
    ) == []
    assert ask_context._extract_question_paths(
        "foo:src/core.py", workspace=tmp_path
    ) == []


def test_maintainer_exact_controlled_workspace_without_unicode_dir(tmp_path: Path) -> None:
    """Workspace has src/core.py and NO 请看src/ directory."""
    _write(tmp_path, "src/core.py", "def run():\n    return 1\n")
    _write(tmp_path, "src/other.py", "def other():\n    return 2\n")
    assert not (tmp_path / "请看src").exists()
    record_pitfall(
        tmp_path,
        title="Core invariant",
        symptom="Bad retry",
        prevention_rule="Check limit",
        anchors=[{"file": "src/core.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-core-only",
    )
    record_pitfall(
        tmp_path,
        title="Other invariant",
        symptom="Bad retry",
        prevention_rule="Check limit",
        anchors=[{"file": "src/other.py", "line": 1, "end_line": 2}],
        pitfall_id="pitfall-other-only",
    )

    for question in ("请看src/core.py:42", "请看src/core.py", "请看src/core.py的实现", "src/core.py的实现"):
        res, _ = ask_context._query_living_knowledge_for_ask(tmp_path, question)
        assert res["paths"] == ["src/core.py"]
        by_id = {item["id"]: item for item in res["pitfalls"]}
        assert "pitfall-core-only" in by_id
        assert "path:src/core.py" in by_id["pitfall-core-only"]["match_reasons"]
        assert by_id["pitfall-core-only"]["score"] >= 40
        assert "pitfall-other-only" not in by_id

    assert ask_context._extract_question_paths("请看src/", workspace=tmp_path) == ["src"]


def test_unspaced_cjk_prefix_rejects_escaping_symlink(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    outside = tmp_path.parent / f"{tmp_path.name}-outside.py"
    outside.write_text("secret = True\n", encoding="utf-8")
    escape_link = tmp_path / "src" / "escape.py"
    try:
        escape_link.symlink_to(outside)
    except OSError:
        outside.unlink(missing_ok=True)
        pytest.skip("symlinks unavailable on this platform")
    try:
        assert ask_context._extract_question_paths(
            "请看src/escape.py:1", workspace=tmp_path
        ) == ["请看src/escape.py"]
    finally:
        outside.unlink(missing_ok=True)
