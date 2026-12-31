"""Tests for MCP consumer integration into Hub agents."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@pytest.mark.asyncio
async def test_discovered_tools_keep_named_schemas_and_forward_json(tmp_path, monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session
    from repobrain_engine.config import MCPServerConfig
    from repobrain_engine.hub import mcp_server
    from repobrain_engine.hub.agents import build_reviewer_agent
    from repobrain_engine.mcp_client import (
        MCPClientManager,
        MCPServerConnection,
        MCPToolError,
    )

    captured = []
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(mcp_server.RepoBrainMCP, "run", lambda self, **kwargs: captured.append(self))
    mcp_server.serve(tmp_path)
    manager = MCPClientManager()
    async with create_connected_server_and_client_session(captured[0]) as session:
        connection = MCPServerConnection(config=MCPServerConfig(name="repo"), session=session, connected=True)
        manager.servers["repo"] = connection
        await manager._discover_tools(connection)
        schemas = {t.get_prefixed_name(manager.tool_prefix): t.input_schema for t in connection.tools}
        prefix = manager.tool_prefix + "repo_"
        assert "task" in schemas[prefix + "get_context"]["properties"]
        reviewer = build_reviewer_agent("offline", workspace=tmp_path, mcp_tools=manager.get_all_tools_as_callables())
        registered = [{t.name: t for t in worker.tools if t.name in schemas} for worker in reviewer.handoffs]
        assert registered
        for tools in registered:
            assert {name: tool.params_json_schema for name, tool in tools.items()} == schemas
            assert all(not tool.strict_json_schema for tool in tools.values())

        decision = registered[0][prefix + "record_decision"]
        response = await decision.on_invoke_tool(
            None, '{"decision":"Keep v1","rationale":"Compatibility","dry_run":true}'
        )
        assert "Keep v1" in response and not (tmp_path / ".repobrain/decisions.jsonl").exists()
        with pytest.raises(TypeError, match="object"):
            await decision.on_invoke_tool(None, "[]")
        raw = await session.call_tool("get_context", {})
        assert raw.isError
        name = prefix + "get_context"
        assert await manager.call_tool(name, {}) == (False, raw.content[0].text)
        with pytest.raises(MCPToolError) as error:
            await registered[0][name].on_invoke_tool(None, "{}")
        assert str(error.value) == raw.content[0].text


def test_build_ask_swarm_without_mcp(tmp_path: Path) -> None:
    """build_ask_swarm works normally when mcp_tools is None."""
    from repobrain_engine.hub.agents import build_ask_swarm

    # Create a minimal module structure
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("x = 1")

    agent = build_ask_swarm("test-model", workspace=tmp_path, mcp_tools=None)
    assert agent.name == "Router"
    # Verify no crash — backward compatible


def test_build_ask_swarm_with_mcp_tools(tmp_path: Path) -> None:
    """build_ask_swarm injects MCP tools into all worker agents."""
    from repobrain_engine.hub.agents import build_ask_swarm

    # Create a minimal module structure
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("x = 1")

    # Simulate MCP tools — sync callables with proper annotations
    def mcp_github_search(query: str) -> str:
        """Search GitHub issues."""
        return f"results for {query}"

    def mcp_brave_search(query: str) -> str:
        """Search the web."""
        return f"web results for {query}"

    mcp_tools = {
        "mcp_github_search": mcp_github_search,
        "mcp_brave_search": mcp_brave_search,
    }

    agent = build_ask_swarm("test-model", workspace=tmp_path, mcp_tools=mcp_tools)
    assert agent.name == "Router"

    # Router should mention MCP in its instructions
    assert "MCP tools available" in agent.instructions

    # Each worker should have the MCP tools added
    for worker in agent.handoffs:
        # Workers get local tools + MCP tools — check MCP tools are present
        tool_names = [t.name for t in worker.tools]
        assert "mcp_github_search" in tool_names, (
            f"{worker.name} missing mcp_github_search, has: {tool_names}"
        )
        assert "mcp_brave_search" in tool_names, (
            f"{worker.name} missing mcp_brave_search, has: {tool_names}"
        )


def test_build_ask_swarm_mcp_in_instructions(tmp_path: Path) -> None:
    """MCP tool names appear in ModuleAgent instructions."""
    from repobrain_engine.hub.agents import build_ask_swarm

    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "server.py").write_text("app = Flask(__name__)")

    def mcp_db_query(sql: str) -> str:
        """Run a SQL query."""
        return sql

    agent = build_ask_swarm(
        "test-model",
        workspace=tmp_path,
        mcp_tools={"mcp_db_query": mcp_db_query},
    )

    # Find the Module_api worker
    module_workers = [w for w in agent.handoffs if w.name.startswith("Module_api")]
    assert len(module_workers) == 1

    worker = module_workers[0]
    assert "mcp_db_query" in worker.instructions
    assert "MCP (Model Context Protocol) tools" in worker.instructions


def test_build_ask_swarm_empty_mcp_tools(tmp_path: Path) -> None:
    """Empty mcp_tools dict behaves same as None — no MCP section."""
    from repobrain_engine.hub.agents import build_ask_swarm

    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "utils.py").write_text("pass")

    agent = build_ask_swarm("test-model", workspace=tmp_path, mcp_tools={})
    assert "MCP tools available" not in agent.instructions


def test_ask_pipeline_mcp_disabled(tmp_path: Path, monkeypatch) -> None:
    """When MCP_ENABLED=false, no MCP connections are attempted."""
    from repobrain_engine.config import reset_settings

    reset_settings()
    monkeypatch.setenv("MCP_ENABLED", "false")
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))

    mock_agent = MagicMock()
    mock_result = MagicMock()
    mock_result.final_output = "test answer"

    with patch(
        "repobrain_engine.hub.agents.build_ask_swarm",
        return_value=mock_agent,
    ) as mock_build, patch(
        "repobrain_engine.hub.pipeline._build_ask_context",
        return_value="test context",
    ), patch(
        "repobrain_engine.hub.agents.create_model",
        return_value="test-model",
    ), patch(
        "agents.Runner.run",
        new_callable=AsyncMock,
        return_value=mock_result,
    ):
        import asyncio

        from repobrain_engine.hub.pipeline import ask_pipeline

        result = asyncio.run(ask_pipeline(tmp_path, "test question"))

        # build_ask_swarm should be called with mcp_tools=None
        mock_build.assert_called_once()
        _, kwargs = mock_build.call_args
        assert kwargs.get("mcp_tools") is None

    assert result == "test answer"


def test_ask_pipeline_mcp_enabled_without_runtime_opt_in(tmp_path: Path, monkeypatch) -> None:
    """MCP must not autoconnect unless RB_ALLOW_MCP is set in process env."""
    from repobrain_engine.config import reset_settings

    reset_settings()
    monkeypatch.setenv("MCP_ENABLED", "true")
    monkeypatch.delenv("RB_ALLOW_MCP", raising=False)
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))

    mock_agent = MagicMock()
    mock_result = MagicMock()
    mock_result.final_output = "test answer"

    with patch(
        "repobrain_engine.hub.agents.build_ask_swarm",
        return_value=mock_agent,
    ) as mock_build, patch(
        "repobrain_engine.hub.pipeline._build_ask_context",
        return_value="test context",
    ), patch(
        "repobrain_engine.hub.agents.create_model",
        return_value="test-model",
    ), patch(
        "agents.Runner.run",
        new_callable=AsyncMock,
        return_value=mock_result,
    ), patch(
        "repobrain_engine.mcp_client.MCPClientManager.initialize",
        new_callable=AsyncMock,
    ) as mock_mcp_init:
        import asyncio

        from repobrain_engine.hub.pipeline import ask_pipeline

        result = asyncio.run(ask_pipeline(tmp_path, "test question"))

        mock_build.assert_called_once()
        _, kwargs = mock_build.call_args
        assert kwargs.get("mcp_tools") is None
        mock_mcp_init.assert_not_called()

    assert result == "test answer"
