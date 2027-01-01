"""Offline streaming, cancellation and retry contracts."""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from repobrain_engine.hub import ask_pipeline as ask
from repobrain_engine.hub.host_runner import _build_text_output_item


@pytest.mark.asyncio
async def test_stream_uses_installed_sdk_and_redacts_before_clipping(monkeypatch, capsys):
    from agents import Runner

    marker = "synthetic-preview-value"
    monkeypatch.setenv("RB_PREVIEW_SECRET", marker)

    async def events():
        yield SimpleNamespace(type="raw_response_event")
        yield SimpleNamespace(
            type="agent_updated_stream_event", new_agent=SimpleNamespace(name="Reader")
        )
        tool = SimpleNamespace(type="tool_call_output_item", output="T" * 96 + marker)
        yield SimpleNamespace(type="run_item_stream_event", item=tool)
        msg = SimpleNamespace(
            type="message_output_item", raw_item=_build_text_output_item("reply " + marker)
        )
        yield SimpleNamespace(type="run_item_stream_event", item=msg)

    result = SimpleNamespace(
        stream_events=events, final_output="complete", cancel=lambda: pytest.fail("cancelled")
    )
    monkeypatch.setattr(Runner, "run_streamed", lambda *args, **kwargs: result)
    answer = await ask._run_with_optional_stream(
        object(), "prompt", stream_enabled=True, progress_label="progress"
    )
    assert answer == "complete"
    output = capsys.readouterr().err
    assert "Reader" in output and "progress" in output
    assert "reply <redacted>" in output
    assert marker[:4] not in output


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_interrupted_stream_is_cancelled_and_cleaned_up(monkeypatch, timeout):
    from agents import Runner

    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    waiting, cleaned, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def events():
        try:
            yield SimpleNamespace(type="raw_response_event")
            waiting.set()
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    result = SimpleNamespace(stream_events=events, cancel=cancelled.set)
    monkeypatch.setattr(Runner, "run_streamed", lambda *args, **kwargs: result)
    task = asyncio.create_task(
        ask._run_with_optional_stream(
            object(), "prompt", timeout=0.1 if timeout else None, stream_enabled=True
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        if not timeout:
            task.cancel()
        with pytest.raises(asyncio.TimeoutError if timeout else asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert cleaned.is_set() and cancelled.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_retry_diagnostic_is_redacted_before_preview(monkeypatch, capsys):
    from agents import Runner

    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "1")
    monkeypatch.setenv("RB_ASK_RETRY_DELAY", "0")
    marker = "synthetic-retry-value"
    monkeypatch.setenv("RB_RETRY_SECRET", marker)
    outcomes = [RuntimeError("503 " + "x" * 140 + marker), SimpleNamespace(final_output="ok")]

    async def run(*args, **kwargs):
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(Runner, "run", run)
    assert await ask._run_with_optional_stream(object(), "prompt") == "ok"
    diagnostic = capsys.readouterr().err
    assert "503" in diagnostic and "Retrying" in diagnostic
    assert marker[:4] not in diagnostic


@pytest.mark.asyncio
@pytest.mark.parametrize("output", [None, " ", ""])
async def test_empty_final_output_is_a_failure(monkeypatch, output):
    from agents import Runner

    async def run(*args, **kwargs):
        return SimpleNamespace(final_output=output)

    monkeypatch.setattr(Runner, "run", run)
    with pytest.raises(ValueError, match="empty"):
        await ask._run_with_optional_stream(object(), "prompt")


def test_malformed_host_response_redacted_before_clipping(monkeypatch):
    from repobrain_engine.hub.host_runner import (
        HostRunnerError,
        parse_host_runner_answer,
    )

    marker = "synthetic-host-preview"
    monkeypatch.setenv("RB_HOST_SECRET", marker)
    with pytest.raises(HostRunnerError) as error:
        parse_host_runner_answer("x" * 393 + marker)
    assert "synthet" not in str(error.value)


def test_non_text_host_answer_is_a_failure():
    from repobrain_engine.hub.host_runner import (
        HostRunnerError,
        parse_host_runner_answer,
    )

    with pytest.raises(HostRunnerError, match="non-empty answer"):
        parse_host_runner_answer('{"answer":{"unexpected":"value"}}')


@pytest.mark.asyncio
async def test_mcp_initialization_error_closes_manager_and_stops_the_request(tmp_path, monkeypatch):
    from repobrain_engine import config, mcp_client
    from repobrain_engine.hub import agents

    marker = "synthetic-connection-token"
    manager = SimpleNamespace(
        initialize=AsyncMock(side_effect=RuntimeError("failed token=" + marker)),
        shutdown=AsyncMock(),
    )
    monkeypatch.setenv("RB_ALLOW_MCP", "1")
    monkeypatch.setattr(mcp_client, "MCPClientManager", lambda: manager)
    monkeypatch.setattr(agents, "create_model", lambda _: "test")
    monkeypatch.setattr(agents, "build_reviewer_agent", lambda *a, **kw: pytest.fail("MCP setup failed"))
    with config.use_workspace_settings(tmp_path):
        config.get_settings().MCP_ENABLED = True
        with pytest.raises(RuntimeError, match="MCP") as error:
            await ask._ask_with_legacy_swarm(tmp_path, "why?")
    assert marker not in str(error.value)
    manager.shutdown.assert_awaited_once()


@pytest.mark.asyncio
async def test_answer_survives_closing_several_mcp_servers(tmp_path, monkeypatch):
    """Closing real server processes must not cancel the request that used them."""
    from repobrain_engine import config
    from repobrain_engine.hub import agents

    script = tmp_path / "server.py"
    script.write_text(
        "from mcp.server.fastmcp import FastMCP\n"
        "server = FastMCP('sample')\n"
        "@server.tool()\n"
        "def ping() -> str:\n"
        "    return 'pong'\n"
        "server.run()\n",
        encoding="utf-8",
    )
    names = ["first", "second"]
    servers = [{"name": name, "command": sys.executable, "args": [str(script)]} for name in names]
    (tmp_path / "mcp_servers.json").write_text(json.dumps({"servers": servers}), encoding="utf-8")

    async def answer(agent, **kwargs):
        return [await agent[f"mcp_{name}_ping"]() for name in names]

    monkeypatch.setenv("RB_ALLOW_MCP", "1")
    monkeypatch.setattr(agents, "create_model", lambda _: "test")
    monkeypatch.setattr(agents, "build_reviewer_agent", lambda *a, mcp_tools, **kw: mcp_tools)
    monkeypatch.setattr(ask, "_run_with_optional_stream", answer)
    with config.use_workspace_settings(tmp_path):
        config.get_settings().MCP_ENABLED = True
        config.get_settings().MCP_SERVERS_CONFIG = "mcp_servers.json"
        assert await ask._ask_with_legacy_swarm(tmp_path, "why?") == ["pong", "pong"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_real_sdk_stream_loop_with_offline_model(monkeypatch, capsys, cancel):
    """Exercise SDK event conversion and cancellation without provider credentials."""
    from agents import Agent, Model
    from openai.types.responses import Response, ResponseCompletedEvent

    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    entered, released = asyncio.Event(), asyncio.Event()

    class OfflineModel(Model):
        async def get_response(self, *args, **kwargs):
            pytest.fail("Stream must remain on the streaming API.")

        async def stream_response(self, *args, **kwargs):
            entered.set()
            try:
                if cancel:
                    await asyncio.Event().wait()
                response = Response(
                    id="offline",
                    created_at=1.0,
                    object="response",
                    model="offline",
                    output=[_build_text_output_item("local answer")],
                    parallel_tool_calls=False,
                    tool_choice="auto",
                    tools=[],
                )
                yield ResponseCompletedEvent(
                    type="response.completed",
                    response=response,
                    sequence_number=0,
                )
            finally:
                released.set()

    task = asyncio.create_task(
        ask._run_with_optional_stream(
            Agent(name="Local", model=OfflineModel()),
            "Q",
            stream_enabled=True,
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await asyncio.wait_for(task, timeout=5) == "local answer"
            assert "local answer" in capsys.readouterr().err
        await asyncio.wait_for(released.wait(), timeout=5)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
