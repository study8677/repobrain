"""Regression tests ensuring failures surface explicitly without fake fallbacks."""

from __future__ import annotations

import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from repobrain_engine.hub import ask_pipeline as ask_mod
from repobrain_engine.hub import refresh_pipeline as refresh_mod
from repobrain_engine.hub.scanner import ScanReport


@pytest.mark.asyncio
async def test_ask_router_failure_propagates_instead_of_falling_back(tmp_path, monkeypatch) -> None:
    import agents
    from repobrain_engine import config
    from repobrain_engine.hub import agents as hub_agents

    rb_dir = tmp_path / ".repobrain"
    (rb_dir / "agents").mkdir(parents=True)
    (rb_dir / "map.md").write_text("auth: authentication\n", encoding="utf-8")
    (rb_dir / "agents" / "auth.md").write_text("# Auth\n", encoding="utf-8")

    monkeypatch.setattr(config, "get_settings", lambda: types.SimpleNamespace(STREAM_ENABLED=False))
    monkeypatch.setattr(hub_agents, "create_model", lambda settings: "test-model")
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")

    async def fail_run(*args, **kwargs):
        raise RuntimeError("router provider error")

    monkeypatch.setattr(agents.Runner, "run", fail_run)

    with pytest.raises(RuntimeError, match="router provider error"):
        await ask_mod._ask_with_agent_md(tmp_path, "How does auth work?")


@pytest.mark.asyncio
async def test_ask_single_module_failure_propagates(tmp_path, monkeypatch) -> None:
    import agents
    from repobrain_engine import config
    from repobrain_engine.hub import agents as hub_agents

    rb_dir = tmp_path / ".repobrain"
    (rb_dir / "agents").mkdir(parents=True)
    (rb_dir / "map.md").write_text("auth: authentication\n", encoding="utf-8")
    (rb_dir / "agents" / "auth.md").write_text("# Auth\n", encoding="utf-8")

    monkeypatch.setattr(config, "get_settings", lambda: types.SimpleNamespace(STREAM_ENABLED=False))
    monkeypatch.setattr(hub_agents, "create_model", lambda settings: "test-model")
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")

    async def run(agent, *args, **kwargs):
        if agent.name == "QuickRouter":
            return types.SimpleNamespace(final_output="MODULES: auth")
        raise RuntimeError("answer provider error")

    monkeypatch.setattr(agents.Runner, "run", run)

    with pytest.raises(RuntimeError, match="answer provider error"):
        await ask_mod._ask_with_agent_md(tmp_path, "How does auth work?")


@pytest.mark.asyncio
async def test_refresh_failed_group_does_not_write_fake_placeholder_doc(tmp_path, monkeypatch) -> None:
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import agents as agents_mod
    from repobrain_engine.hub import scanner

    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("RB_REFRESH_RETRY_COUNT", "0")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    reset_settings()

    group = types.SimpleNamespace(
        name="core",
        files=[types.SimpleNamespace(rel_path="src/a.py", content="x = 1\n", language="Python")],
    )
    agent = types.SimpleNamespace(name="RefreshModule_src_core")

    monkeypatch.setattr(agents_mod, "create_model", lambda settings: "test-model")
    monkeypatch.setattr(agents_mod, "build_refresh_agent", lambda model: types.SimpleNamespace(name="Conventions"))
    monkeypatch.setattr(agents_mod, "build_refresh_git_agent", lambda model, ws: types.SimpleNamespace(name="Git"))
    monkeypatch.setattr(agents_mod, "build_refresh_module_swarm_v2", lambda model, ws: [("src", [("core", group, agent)])])
    monkeypatch.setattr(scanner, "detect_modules", lambda ws: ["src"])
    monkeypatch.setattr(scanner, "resolve_module_path", lambda ws, mod: ws / mod)
    monkeypatch.setattr(scanner, "full_scan", lambda ws: ScanReport(root=ws))
    monkeypatch.setattr(scanner, "extract_structure", lambda ws: "# Structure\n")
    monkeypatch.setattr(scanner, "build_knowledge_graph", lambda ws, rep: {})
    monkeypatch.setattr(scanner, "render_knowledge_graph_markdown", lambda g: "# Graph\n")
    monkeypatch.setattr(scanner, "render_knowledge_graph_mermaid", lambda g: "graph TD\n")
    monkeypatch.setattr(refresh_mod, "_get_head_sha", lambda ws: "head-1")
    monkeypatch.setattr(refresh_mod, "_build_module_registry_entries", lambda *args: [])

    async def fake_map(*args, **kwargs):
        return "# Module Map\n"

    monkeypatch.setattr(refresh_mod, "_generate_map_md", fake_map)

    async def run(curr_agent, *args, **kwargs):
        if curr_agent.name == "RefreshModule_src_core":
            raise RuntimeError("model failed")
        if curr_agent.name == "Git":
            (tmp_path / ".repobrain/modules/_git_insights.md").write_text("# Git\n", encoding="utf-8")
        return types.SimpleNamespace(final_output="# Output\n")

    mock_agents_module = MagicMock()
    mock_agents_module.Runner.run = AsyncMock(side_effect=run)
    mock_agents_module.Agent = MagicMock()
    mock_agents_module.set_tracing_disabled = MagicMock()

    with patch.dict("sys.modules", {"agents": mock_agents_module}):
        status = await refresh_mod._refresh_pipeline_into_generation(tmp_path)

    assert status.groups["src/core"] == "failed"
    assert status.overall_status == "failed"
    assert not (tmp_path / ".repobrain/agents/src.md").exists()
    assert not (tmp_path / ".repobrain/agents/src/core.md").exists()
