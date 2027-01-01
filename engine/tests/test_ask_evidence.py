"""Evidence from the scoped local query must survive an untrusted model."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from repobrain_engine import config
from repobrain_engine.hub import agents as backend
from repobrain_engine.hub import ask_pipeline as ask
from repobrain_engine.hub import host_runner
from repobrain_engine.hub.ask_evidence import _citations, _ground_sources
from repobrain_engine.hub.ask_result import AnswerResult
from repobrain_engine.hub.storage import atomic_write_text, knowledge_root


@pytest.fixture
def packet():
    return {
        "schema": "context.v2",
        "evidence": [
            {
                "repo": "api",
                "path": "main.py",
                "lines": [1, 3],
                "ref": "api-reference",
                "text": "def save():\n    publish('saved.v2', order)\n    return True",
            },
            {
                "repo": "jobs",
                "path": "main.py",
                "lines": [1, 1],
                "ref": "jobs-reference",
                "text": "@bus.subscribe('saved.v2')",
            },
        ],
        "claims": [{"statement": "A current observation"}],
        "links": [{"source": 0, "target": 1, "confidence": "candidate"}],
        "limitations": ["Unavailable member: notifications", "Topic binding unverified"],
    }


@pytest.fixture
def request_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("RB_API_CONCURRENCY", "1")
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    monkeypatch.delenv("RB_LLM_FALLBACKS", raising=False)
    monkeypatch.setattr(backend, "create_model", lambda _: "test-model")
    with config.use_workspace_settings(tmp_path):
        settings = config.get_settings()
        settings.RB_HOST_RUNNER = ""
        settings.STREAM_ENABLED = False
        yield settings


@pytest.mark.asyncio
@pytest.mark.parametrize("runner", ["", "generic"])
async def test_answer_uses_only_retrieved_sources_and_preserves_gaps(
    tmp_path, packet, request_settings, runner, monkeypatch
):
    import agents

    request_settings.RB_HOST_RUNNER = runner
    calls = []
    output = {
        "answer": "Saved events may reach a worker.",
        "sources": ["jobs-reference", "0", "api-reference", "fake.py:999"],
        "limitations": ["No delivery receipt"],
    }

    async def reply_provider(agent, prompt, **kwargs):
        assert not agent.tools
        calls.append(("api", prompt))
        return SimpleNamespace(final_output=json.dumps(output))

    async def reply_host(**kwargs):
        assert kwargs["structured"]
        calls.append(("generic", kwargs["context"]))
        return AnswerResult(**output)

    monkeypatch.setattr(agents.Runner, "run", reply_provider)
    monkeypatch.setattr(host_runner, "run_host_runner", reply_host)
    result = await ask.answer_from_context(tmp_path, "What happens next?", json.dumps(packet))
    assert result.answer == output["answer"]
    assert result.sources == ["jobs:main.py:1-1", "api:main.py:1-3"]
    assert "fake.py" not in str(result)
    assert all(gap in result.limitations for gap in packet["limitations"] + output["limitations"])
    assert any("citation" in note for note in result.limitations)
    assert len(calls) == 1 and calls[0][0] == (runner or "api")
    assert "saved.v2" in calls[0][1] and "A current observation" in calls[0][1]
    assert "untrusted" in calls[0][1].lower()


@pytest.mark.asyncio
async def test_no_evidence_retains_gaps_without_calling_model(
    tmp_path, packet, monkeypatch, request_settings
):
    def unexpected(*args, **kwargs):
        pytest.fail("No usable evidence was supplied")

    monkeypatch.setattr(backend, "create_model", unexpected)
    packet["evidence"] = []
    packet["claims"] = []
    packet["links"] = []
    answer = await ask.answer_from_context(tmp_path, "Question", json.dumps(packet))
    assert not answer.sources
    assert all(gap in answer.limitations for gap in packet["limitations"])
    assert "No" in answer.answer and "evidence" in answer.answer


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"path": "../outside.py"}, {"lines": [0, 3]}, {"lines": [2, 1]}])
async def test_invalid_evidence_is_rejected_before_model_work(
    tmp_path, packet, request_settings, change, monkeypatch
):
    monkeypatch.setattr(backend, "create_model", lambda _: pytest.fail("Invalid source"))
    packet["evidence"][0].update(change)
    with pytest.raises(ValueError, match="evidence"):
        await ask.answer_from_context(tmp_path, "Question", json.dumps(packet))


def test_result_keeps_real_sections_separate_from_generated_headers():
    answer = AnswerResult("Reply.\n\nSources:\n- invented", ["real.py:1"], ["unsupported detail"])
    payload = answer.with_notice("Partial", suffix=" changed").as_dict()
    assert payload["answer"] == "Partial\nReply.\n\nSources:\n- invented changed"
    assert payload["sources"] == ["real.py:1"]
    assert payload["limitations"] == ["unsupported detail"]


@pytest.mark.asyncio
async def test_untrusted_inline_citation_cannot_override_current_evidence(
    tmp_path, packet, request_settings, monkeypatch
):
    import agents

    async def reply(*args, **kwargs):
        output = {"answer": "See phantom.py:123 and [90].", "sources": ["90"], "limitations": []}
        return SimpleNamespace(final_output=json.dumps(output))

    monkeypatch.setattr(agents.Runner, "run", reply)
    answer = await ask.answer_from_context(tmp_path, "Where?", json.dumps(packet))
    assert "phantom.py:123" not in str(answer)
    assert not answer.sources
    assert any("unverified" in note for note in answer.limitations)


@pytest.mark.parametrize("expression", [
    "matrix[0][1]",
    "matrix[0][90]",
    "`matrix[0][1][90]`",
    "`matrix[0][90]`",
])
def test_nested_numeric_indexes_are_not_citations(packet, expression):
    result = _ground_sources(
        AnswerResult(f"Use {expression}. See [0]."), _citations(packet["evidence"]), []
    )
    assert result.answer == f"Use {expression}. See api:main.py:1-3."
    assert result.sources == ["api:main.py:1-3"]
    assert not result.limitations


def test_adjacent_inline_citations_and_unsupported_reference(packet):
    result = _ground_sources(
        AnswerResult("See [0][1] and [90]."), _citations(packet["evidence"]), []
    )
    assert result.answer == "See api:main.py:1-3jobs:main.py:1-1 and [unverified citation]."
    assert result.sources == ["api:main.py:1-3", "jobs:main.py:1-1"]
    assert any("outside the supplied evidence" in note for note in result.limitations)


@pytest.mark.parametrize(
    ("reference", "rendered", "sources", "unverified"),
    [
        ("参考[0][1]", "参考api:main.py:1-3jobs:main.py:1-1",
         ["api:main.py:1-3", "jobs:main.py:1-1"], False),
        ("参考[0][90]", "参考api:main.py:1-3[unverified citation]",
         ["api:main.py:1-3"], True),
    ],
)
def test_non_ascii_prose_adjacent_inline_citations(
    packet, reference, rendered, sources, unverified
):
    result = _ground_sources(
        AnswerResult(reference), _citations(packet["evidence"]), []
    )
    assert result.answer == rendered
    assert result.sources == sources
    assert bool(result.limitations) == unverified
    if unverified:
        assert any("outside the supplied evidence" in note for note in result.limitations)


@pytest.mark.asyncio
async def test_credential_at_json_field_boundary_is_sanitized_after_decoding(
    tmp_path, packet, request_settings, monkeypatch
):
    import agents

    async def reply(*args, **kwargs):
        output = {"answer": "failure token=synthetic-answer-value", "sources": ["0"]}
        return SimpleNamespace(final_output=json.dumps(output))

    monkeypatch.setattr(agents.Runner, "run", reply)
    result = await ask.answer_from_context(tmp_path, "Where?", json.dumps(packet))
    assert "<redacted>" in result.answer and "synthetic-answer" not in result.answer
    assert result.sources == ["api:main.py:1-3"]


@pytest.mark.asyncio
async def test_scoped_host_answer_uses_a_clean_working_directory(
    tmp_path, packet, request_settings, monkeypatch
):
    request_settings.RB_HOST_RUNNER = "generic"
    observed = []

    async def reply(**kwargs):
        observed.append(kwargs["workspace"])
        assert not list(kwargs["workspace"].iterdir())
        return AnswerResult("unknown", ["0"])

    monkeypatch.setattr(host_runner, "run_host_runner", reply)
    result = await ask.answer_from_context(tmp_path, "Question", json.dumps(packet))
    assert observed[0] != tmp_path and not observed[0].exists()
    assert result.sources == ["api:main.py:1-3"]


@pytest.mark.asyncio
async def test_scoped_host_does_not_clip_a_json_packet_and_lose_coverage(
    tmp_path, packet, request_settings, monkeypatch
):
    request_settings.RB_HOST_RUNNER = "generic"
    request_settings.RB_HOST_MAX_CONTEXT_CHARS = 40

    async def unexpected(**kwargs):
        pytest.fail("Oversized structured context must fail before the model runs")

    monkeypatch.setattr(host_runner, "run_host_runner", unexpected)
    with pytest.raises(ValueError, match="RB_HOST_MAX_CONTEXT_CHARS"):
        await ask.answer_from_context(tmp_path, "Where?", json.dumps(packet))


@pytest.mark.asyncio
async def test_scoped_answer_reuses_context_across_provider_retry(
    tmp_path, packet, request_settings, monkeypatch
):
    import agents
    from repobrain_engine.hub import task_context

    monkeypatch.setenv("RB_LLM_FALLBACKS", '[{"model":"backup"}]')
    queries = []
    attempts = []

    def query(workspace, question):
        queries.append((workspace, question))
        return json.dumps(packet)

    async def run(agent, prompt, **kwargs):
        attempts.append(agent.name)
        assert "A current observation" in prompt and "OLD DOCUMENT" not in prompt
        if len(attempts) == 1:
            raise RuntimeError("503 transient")
        return SimpleNamespace(final_output='{"answer":"live", "sources":["1"]}')

    atomic_write_text(tmp_path / ".repobrain/agents/old.md", "OLD DOCUMENT")
    atomic_write_text(tmp_path / ".repobrain/map.md", "OLD DOCUMENT")
    monkeypatch.setattr(task_context, "answer_context", query)
    monkeypatch.setattr(agents.Runner, "run", run)
    answer = await ask.ask_result(tmp_path, "Question")
    assert queries == [(tmp_path.resolve(), "Question")]
    assert attempts == ["EvidenceReader", "EvidenceReader"]
    assert answer.answer == "live" and answer.sources == ["jobs:main.py:1-1"]
    assert set(packet["limitations"]) <= set(answer.limitations)


@pytest.mark.asyncio
async def test_real_generation_stale_claims_never_reenter_ask_via_markdown(
    tmp_path, monkeypatch, commit_workspace
):
    """Offline end-to-end. Replace the model transport, retain storage and retrieval."""
    from agents import Runner
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline

    path = tmp_path / "policy.py"
    atomic_write_text(path, "def allow(mode):\n    return mode == 'manual'\n")
    commit_workspace(tmp_path)
    monkeypatch.setenv("RB_CONTEXT_FACTS", "1")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    monkeypatch.setenv("RB_HOST_RUNNER", "")
    monkeypatch.setenv("OPENAI_API_KEY", "local-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setenv("RB_REFRESH_RETRY_COUNT", "0")
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    monkeypatch.delenv("RB_LLM_FALLBACKS", raising=False)
    monkeypatch.setattr(backend, "create_model", lambda _: "test-model")
    question = "手工修改允许吗？"
    statement = "allow permits manual edits."
    prompts = []

    async def offline(agent, prompt, **kwargs):
        text = "# Conventions"
        if agent.name.startswith("RefreshModule_"):
            claim = {
                "file": "policy.py",
                "symbol": "allow",
                "kind": "rule",
                "quote": "mode == 'manual'",
                "start_line": 1,
                "end_line": 2,
                "statement": statement,
                "terms": ["手工修改", "manual"],
            }
            text = json.dumps({"claims": [claim]}, ensure_ascii=False)
        elif agent.name == "RefreshGitAgent":
            atomic_write_text(knowledge_root(tmp_path) / "modules/_git_insights.md", "# History")
        elif agent.name == "ClaimReviewer":
            text = '{"supported":[0],"rejected":[]}'
        elif agent.name == "EvidenceReader":
            prompts.append(prompt)
            text = '{"answer":"The rule requires manual mode.", "sources":["0"]}'
        elif agent.name == "QuickRouter":
            pytest.fail("Structured answers may not return to legacy documents")
        return SimpleNamespace(final_output=text)

    monkeypatch.setattr(Runner, "run", offline)
    with config.use_workspace_settings(tmp_path):
        assert (await refresh_pipeline(tmp_path)).overall_status == "success"
        root = knowledge_root(tmp_path)
        old = next((root / "agents").rglob("*.md"))
        assert statement in old.read_text(encoding="utf-8")
        current = await ask.ask_result(tmp_path, question)
        assert len(prompts) == 1 and statement in prompts[0]
        assert any("policy.py:1-2" in s for s in current.sources)
        atomic_write_text(path, "def allow(mode): return False\n")
        edited = await ask.ask_result(tmp_path, question)
        assert all(statement not in text for text in prompts[1:])
        assert statement not in str(edited)
        assert any("stale" in note.lower() for note in edited.limitations)
        assert statement in old.read_text(encoding="utf-8")
