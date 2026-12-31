"""The consumer shares stdio with the CLI and MCP server."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult, TextContent
from repobrain_engine import config
from repobrain_engine.mcp_client import (
    MCPClientManager,
    MCPServerConnection,
    MCPTool,
    MCPToolError,
)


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
        connection.tools.append(tool)
        name = tool.get_prefixed_name(client.tool_prefix)
        ok, message = await client.call_tool(name, {})
        assert not ok
        wrapper = client._create_tool_wrapper(connection, tool)
        with pytest.raises(MCPToolError, match="Error calling MCP tool") as error:
            await wrapper()
        assert marker not in str(error.value)
        connection.connected = False
        with pytest.raises(MCPToolError, match="not connected") as disconnected:
            await wrapper()
        assert await client.call_tool(name, {}) == (False, str(disconnected.value))
        await client.shutdown()
    captured = capsys.readouterr()
    assert "Error calling MCP tool" in message
    assert "disconnecting" in captured.err and captured.out == ""
    assert marker not in message + captured.err


@pytest.mark.asyncio
@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("kind", ["text", "structured", "empty"])
async def test_server_error_flag_survives_content_extraction(is_error, kind):
    marker = "synthetic-tool-value"
    text = f"lookup token={marker}" if is_error else "Error: example of successful output"
    response = CallToolResult(
        isError=is_error,
        content=[TextContent(type="text", text=text)] if kind == "text" else [],
        structuredContent={"message": text} if kind == "structured" else None,
    )
    client = MCPClientManager()
    tool = MCPTool("lookup", "Lookup", "sample", {}, "lookup")
    client.servers["sample"] = MCPServerConnection(
        config=config.MCPServerConfig(name="sample"), connected=True, tools=[tool],
        session=SimpleNamespace(call_tool=AsyncMock(return_value=response)),
    )
    ok, payload = await client.call_tool(tool.get_prefixed_name(client.tool_prefix), {})
    assert ok is not is_error
    if is_error:
        assert isinstance(payload, str) and payload and marker not in payload
        if kind != "empty":
            assert "lookup" in payload
    elif kind != "empty":
        assert payload == (text if kind == "text" else {"message": text})
