"""The consumer shares stdio with the CLI and MCP server."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from repobrain_engine import config
from repobrain_engine.mcp_client import MCPClientManager, MCPServerConnection, MCPTool


@pytest.mark.asyncio
async def test_connection_diagnostics_are_redacted_and_stay_off_stdout(tmp_path, monkeypatch, capsys):
    marker = "synthetic-connection-detail"
    with config.use_workspace_settings(tmp_path):
        config.get_settings().MCP_ENABLED = True
        server = config.MCPServerConfig(name="sample")
        client = MCPClientManager()
        monkeypatch.setattr(client, "_load_server_configs", lambda: [server])
        monkeypatch.setattr(
            client,
            "_connect_stdio",
            AsyncMock(side_effect=RuntimeError(f"connection failed Authorization: Bearer {marker}")),
        )
        await client.initialize()
        error = client.get_status()["servers"]["sample"]["error"]
        await client.shutdown()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "connection failed" in error and "sample" in captured.err
    assert marker not in captured.err + error


@pytest.mark.asyncio
async def test_mocked_tool_and_shutdown_errors_are_sanitized(tmp_path, capsys):
    marker = "synthetic-tool-value"
    failure = RuntimeError(f"provider rejected token={marker}")
    with config.use_workspace_settings(tmp_path):
        client = MCPClientManager()
        server = config.MCPServerConfig(name="sample")
        connection = MCPServerConnection(
            config=server,
            connected=True,
            session=SimpleNamespace(
                call_tool=AsyncMock(side_effect=failure),
                __aexit__=AsyncMock(side_effect=failure),
            ),
        )
        client.servers["sample"] = connection
        tool = MCPTool("info", "Lookup", "sample", {}, "info")
        message = await client._create_tool_wrapper(connection, tool)()
        await client.shutdown()
    captured = capsys.readouterr()
    assert "Error calling MCP tool" in message
    assert "disconnecting" in captured.err and captured.out == ""
    assert marker not in message + captured.err
