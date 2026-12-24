"""Configured headers must reach HTTP MCP servers on every request."""

from __future__ import annotations

import asyncio
import json
import socket
from contextlib import asynccontextmanager

import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

from repobrain_engine import config
from repobrain_engine.mcp_client import MCPClientManager

_HEADERS = {"X-Workspace": "demo"}


@asynccontextmanager
async def _header_server():
    """Serve one tool on localhost and answer 400 without the expected header."""
    server = FastMCP("sample")

    @server.tool()
    def ping() -> str:
        return "pong"

    app = server.streamable_http_app()
    statuses = []

    async def checked(scope, receive, send):
        if scope["type"] == "http":
            present = dict(scope["headers"]).get(b"x-workspace") == b"demo"
            statuses.append(200 if present else 400)
            if not present:
                await send({"type": "http.response.start", "status": 400, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await app(scope, receive, send)

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        runner = uvicorn.Server(uvicorn.Config(checked, log_level="error"))
        task = asyncio.create_task(runner.serve(sockets=[listener]))
        while not runner.started:
            assert not task.done(), "test server failed to start"
            await asyncio.sleep(0.01)
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}/mcp", statuses
        finally:
            runner.should_exit = True
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["http", "streamable-http", "sse"])
async def test_configured_headers_reach_discovery_and_calls(tmp_path, transport):
    async with _header_server() as (url, statuses):
        entry = {
            "name": "sample",
            "transport": transport,
            "url": url,
            "headers": _HEADERS,
        }
        servers = tmp_path / "mcp_servers.json"
        servers.write_text(json.dumps({"servers": [entry]}), encoding="utf-8")
        with config.use_workspace_settings(tmp_path):
            config.get_settings().MCP_ENABLED = True
            client = MCPClientManager(config_path=str(servers))
            await client.initialize()
            try:
                assert client.get_status()["servers"]["sample"]["connected"]
                assert [tool.original_name for tool in client.get_all_tools()] == ["ping"]
                assert await client.call_tool("mcp_sample_ping", {}) == (True, "pong")
            finally:
                await client.shutdown()
    assert statuses and set(statuses) == {200}


@pytest.mark.parametrize("variable", ["HEADERS", "headers"])
@pytest.mark.parametrize("value", ['{"X-Other": "1"}', "[1]", "not json", ""])
def test_headers_come_only_from_the_server_entry(tmp_path, monkeypatch, variable, value):
    """An unrelated environment variable must not change or drop any entry."""
    monkeypatch.setenv(variable, value)
    url = "http://localhost:8000/mcp"
    entries = [
        {"name": "local", "command": "echo"},
        {"name": "plain", "transport": "http", "url": url},
        {"name": "custom", "transport": "http", "url": url, "headers": _HEADERS},
    ]
    servers = tmp_path / "mcp_servers.json"
    servers.write_text(json.dumps({"servers": entries}), encoding="utf-8")

    loaded = MCPClientManager(config_path=str(servers))._load_server_configs()

    assert [(entry.name, entry.headers) for entry in loaded] == [
        ("local", {}),
        ("plain", {}),
        ("custom", _HEADERS),
    ]
