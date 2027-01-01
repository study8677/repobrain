"""Host knowledge selection follows model decisions, independent of query language."""
import json
from types import SimpleNamespace

import pytest
from repobrain_engine.hub.ask_pipeline import _build_host_runner_agent_context


@pytest.fixture
def knowledge(tmp_path):
    root = tmp_path / '.repobrain'
    docs = root / 'agents'
    (docs / 'security').mkdir(parents=True)
    (root / 'map.md').write_text('security: authentication; audit: event history')
    (docs / 'aaa.md').write_text('UNRELATED FIRST DOCUMENT')
    (docs / 'audit.md').write_text('AUDIT KNOWLEDGE')
    (docs / 'security' / 'auth.md').write_text('AUTH KNOWLEDGE')
    return tmp_path


@pytest.fixture
def settings():
    return SimpleNamespace(RB_HOST_RUNNER='generic', RB_HOST_MODEL='model',
                           RB_HOST_COMMAND='host {prompt_file}',
                           RB_HOST_OUTPUT_MODE='file', RB_HOST_TIMEOUT_SECONDS=30)


@pytest.mark.asyncio
@pytest.mark.parametrize('question', ['用户登录后如何检查权限？', 'How are permissions checked?',
                                     'AuthService 如何记录审计日志？'])
async def test_model_selects_cross_language_and_nested_documents(knowledge, settings, monkeypatch, question):
    def route(**kwargs):
        assert question in kwargs['prompt']
        assert 'security/auth.md' in kwargs['prompt']
        assert 'authentication' in kwargs['prompt']
        assert kwargs['command'] == settings.RB_HOST_COMMAND
        assert kwargs['timeout_seconds'] == 30
        return json.dumps({'answer': 'These modules explain the flow.',
                           'sources': ['security/auth.md', 'audit.md', 'security/auth.md'],
                           'limitations': []})
    monkeypatch.setattr('repobrain_engine.hub.host_runner.run_host_text_generation', route)
    context = await _build_host_runner_agent_context(knowledge, question, settings)
    assert context.count('AUTH KNOWLEDGE') == 1
    assert 'AUDIT KNOWLEDGE' in context
    assert 'UNRELATED FIRST DOCUMENT' not in context


@pytest.mark.asyncio
@pytest.mark.parametrize('result', ['invalid JSON', 'timeout', [], ['../../outside.md'], ['missing.md']])
async def test_failed_or_empty_routing_never_selects_arbitrary_documents(knowledge, settings, monkeypatch, result):
    def route(**kwargs):
        if result == 'timeout':
            raise TimeoutError('backend failed')
        if isinstance(result, str):
            return result
        return json.dumps({'answer': 'Selection', 'sources': result, 'limitations': []})
    monkeypatch.setattr('repobrain_engine.hub.host_runner.run_host_text_generation', route)
    context = await _build_host_runner_agent_context(knowledge, '权限检查', settings)
    assert 'Inspect source files directly' in context
    assert 'AUTH KNOWLEDGE' not in context
    assert 'UNRELATED FIRST DOCUMENT' not in context
    assert 'authentication' in context


@pytest.mark.asyncio
async def test_no_knowledge_skips_routing(tmp_path, settings, monkeypatch):
    def unexpected(**kwargs):
        pytest.fail('No model call is needed without knowledge documents')
    monkeypatch.setattr('repobrain_engine.hub.host_runner.run_host_text_generation', unexpected)
    assert await _build_host_runner_agent_context(tmp_path, '权限检查', settings) == ''


@pytest.mark.asyncio
async def test_large_map_routes_by_late_group_summary(tmp_path, settings, monkeypatch):
    from repobrain_engine.hub.incremental_artifacts import render_incremental_map

    root = tmp_path / ".repobrain"
    docs = root / "agents" / "shop"
    docs.mkdir(parents=True)
    groups = {}
    for i in range(205):
        key = f"group_{i:03}"
        label = f"shop/{key}.md"
        summary = "退货入账" if i == 204 else f"Inventory {i}"
        (docs / f"{key}.md").write_text(
            summary + " details" * 45 + "\n" + f"Body {i}!", encoding="utf-8"
        )
        groups[key] = {'module': "shop", 'group_name': key, 'artifact_path': f"agents/{label}",
                           'files': [f"shop/{key}.py"]}
    render_incremental_map(root, {"groups": groups})
    original = (root / "map.md").read_bytes()
    assert "退货入账" not in original.decode("utf-8")[:20_000]

    prompts = []

    def route(**kwargs):
        prompts.append(kwargs["prompt"])
        return json.dumps({"answer": "Refunds", "sources": ["shop/group_204.md"], "limitations": []})

    monkeypatch.setattr("repobrain_engine.hub.host_runner.run_host_text_generation", route)
    context = await _build_host_runner_agent_context(tmp_path, "Who credits refunds?", settings)
    assert len(prompts) == 1
    view = prompts[0].split("## .repobrain/map.md\n\n", 1)[1]
    assert len(view) <= 20_000
    assert "Body " not in view
    assert "`shop/group_204.md` 退货入账" in view
    for key in groups:
        assert view.count(f"`shop/{key}.md`") == 1
    assert "Body 204!" in context and "Body 0!" not in context
    assert (root / "map.md").read_bytes() == original


@pytest.mark.parametrize("index", [None, "{", "[]", "[null]", '[{"artifact_path":"../bad.md"}]'])
def test_large_unstructured_map_marks_partial_view(knowledge, index):
    from repobrain_engine.hub.ask_context import _host_routing_map, _iter_agent_docs

    root = knowledge / ".repobrain"
    (root / "map.md").write_text("legacy " * 4000, encoding="utf-8")
    if index is not None:
        (root / "map_entries.json").write_text(index, encoding="utf-8")
    view = _host_routing_map(root, dict(_iter_agent_docs(root / "agents")))
    assert view.startswith("legacy ")
    assert "partial map" in view
    assert len(view) <= 20_000


@pytest.mark.parametrize("bad_label", ["agents/aaa.md", "agents/../outside.md", "audit.md"])
def test_duplicate_and_foreign_index_paths_are_not_used(knowledge, bad_label):
    from repobrain_engine.hub.ask_context import _host_routing_map, _iter_agent_docs

    root = knowledge / ".repobrain"
    (root / "map.md").write_text("legacy " * 4000, encoding="utf-8")
    entries = [{"artifact_path": name, "summary": "UNTRUSTED ROW"}
               for name in ("agents/aaa.md", "agents/security/auth.md", bad_label)]
    (root / "map_entries.json").write_text(json.dumps(entries), encoding="utf-8")
    view = _host_routing_map(root, dict(_iter_agent_docs(root / "agents")))
    assert "partial map" in view and "UNTRUSTED ROW" not in view


@pytest.mark.asyncio
async def test_unreadable_host_document_survives_model_omission(knowledge, settings, monkeypatch):
    from repobrain_engine.hub.ask_pipeline import _ask_with_host_runner
    from repobrain_engine.hub.host_runner import HostRunnerAnswer

    settings.RB_HOST_MAX_CONTEXT_CHARS = 60_000
    (knowledge / ".repobrain/agents/audit.md").write_text("  ")
    monkeypatch.setattr(
        "repobrain_engine.hub.host_runner.run_host_text_generation",
        lambda **kw: '{"answer":"selected","sources":["audit.md","security/auth.md"]}',
    )

    async def reply(**kwargs):
        assert "audit.md" in kwargs["context"] and "AUTH KNOWLEDGE" in kwargs["context"]
        return HostRunnerAnswer("answer omitted gaps", [], [])

    monkeypatch.setattr("repobrain_engine.hub.host_runner.run_host_runner", reply)
    answer = await _ask_with_host_runner(knowledge, "Where are checks defined?", settings)
    assert "answer omitted gaps" in str(answer)
    assert any("audit" in text for text in answer.limitations)


@pytest.mark.asyncio
async def test_host_does_not_invent_answers_when_selected_knowledge_is_missing(knowledge, settings, monkeypatch):
    from repobrain_engine.hub.ask_pipeline import _ask_with_host_runner

    settings.RB_HOST_MAX_CONTEXT_CHARS = 60_000
    (knowledge / ".repobrain/agents/audit.md").write_text(" ")
    monkeypatch.setattr(
        "repobrain_engine.hub.host_runner.run_host_text_generation",
        lambda **kw: '{"answer":"selected","sources":["audit.md"]}',
    )

    async def unexpected(**kwargs):
        pytest.fail("All selected docs failed, no further call is permitted")

    monkeypatch.setattr("repobrain_engine.hub.host_runner.run_host_runner", unexpected)
    with pytest.raises(RuntimeError, match="audit"):
        await _ask_with_host_runner(knowledge, "Where?", settings)


@pytest.mark.asyncio
async def test_host_router_error_propagates_without_exposing_diagnostics(knowledge, settings, monkeypatch, caplog):
    from repobrain_engine.hub.ask_pipeline import _ask_with_host_runner
    from repobrain_engine.hub.host_runner import HostRunnerError

    settings.RB_HOST_MAX_CONTEXT_CHARS = 60_000
    marker = "synthetic-host-detail"

    def failed(**kwargs):
        raise HostRunnerError(f"timeout Authorization: Bearer {marker}")

    async def unexpected(**kwargs):
        pytest.fail("A routing failure must not silently change the backend")

    monkeypatch.setattr("repobrain_engine.hub.host_runner.run_host_text_generation", failed)
    monkeypatch.setattr("repobrain_engine.hub.host_runner.run_host_runner", unexpected)
    with pytest.raises(HostRunnerError, match="routing") as exc:
        await _ask_with_host_runner(knowledge, "Where?", settings)
    assert marker not in str(exc.value) + caplog.text


def _inline_knowledge(tmp_path, *texts):
    """Knowledge documents of known on-disk sizes (UTF-8, no trailing newline)."""
    docs = tmp_path / '.repobrain' / 'agents'
    docs.mkdir(parents=True)
    (tmp_path / '.repobrain' / 'map.md').write_text('map')
    for index, text in enumerate(texts):
        (docs / f'doc{index}.md').write_bytes(text.encode('utf-8'))
    return tmp_path


async def _routed(workspace, settings, monkeypatch, limit):
    calls = []

    def route(**kwargs):
        calls.append(kwargs)
        return json.dumps({'answer': 'Selection', 'sources': [], 'limitations': []})

    monkeypatch.setenv('RB_HOST_INLINE_MAX_CHARS', str(limit))
    monkeypatch.setattr('repobrain_engine.hub.host_runner.run_host_text_generation', route)
    await _build_host_runner_agent_context(workspace, 'question', settings)
    return bool(calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(('texts', 'limit', 'routed'), [
    (('a', 'b'), 3, False),
    (('a', 'b'), 2, False),
    (('a', 'b'), 1, True),
    (('中', '文'), 7, False),
    (('中', '文'), 6, False),
    (('中', '文'), 5, True),
    (('中', '文'), 2, True),
], ids=['ascii-below', 'ascii-exact', 'ascii-above',
        'multibyte-below', 'multibyte-exact', 'multibyte-above', 'multibyte-at-character-count'])
async def test_inline_threshold_is_a_byte_budget(tmp_path, settings, monkeypatch, texts, limit, routed):
    # 'a' and 'b' are 1 byte each on disk, '中' and '文' are 3 bytes each in UTF-8.
    workspace = _inline_knowledge(tmp_path, *texts)
    assert await _routed(workspace, settings, monkeypatch, limit) is routed


@pytest.mark.asyncio
@pytest.mark.parametrize(('texts', 'routed'), [(('a', 'b'), True), (('', ''), True), (('a',), False)],
                         ids=['several-documents', 'empty-documents', 'single-document'])
async def test_zero_disables_inline_selection_but_not_the_single_document_shortcut(
        tmp_path, settings, monkeypatch, texts, routed):
    workspace = _inline_knowledge(tmp_path, *texts)
    assert await _routed(workspace, settings, monkeypatch, 0) is routed

