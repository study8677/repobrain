"""Failed MCP handshakes must tear down entered session and transport contexts."""

from __future__ import annotations

import asyncio
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from repobrain_engine.config import MCPServerConfig
from repobrain_engine.mcp_client import MCPClientManager, MCPServerConnection


class _FakeTransportCM:
    def __init__(self, events: list[str], *, stream_tuple: tuple[object, ...]) -> None:
        self.events = events
        self.stream_tuple = stream_tuple

    async def __aenter__(self):
        self.events.append("transport.enter")
        return self.stream_tuple

    async def __aexit__(self, exc_type, exc, tb):
        self.events.append("transport.exit")
        return False


def _make_fake_session_cls(
    events: list[str],
    *,
    fail_enter: bool = False,
    fail_initialize: bool = False,
):
    class _FakeClientSession:
        def __init__(self, read_stream, write_stream) -> None:
            self.read_stream = read_stream
            self.write_stream = write_stream

        async def __aenter__(self):
            events.append("session.enter")
            if fail_enter:
                raise RuntimeError("session enter failed")
            return self

        async def __aexit__(self, exc_type, exc, tb):
            events.append("session.exit")
            return False

        async def initialize(self):
            events.append("session.initialize")
            if fail_initialize:
                raise RuntimeError("handshake failed")

    return _FakeClientSession


def _install_fake_mcp_modules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    events: list[str],
    fail_enter: bool = False,
    fail_initialize: bool = False,
) -> None:
    mcp_mod = types.ModuleType("mcp")
    mcp_mod.ClientSession = _make_fake_session_cls(
        events,
        fail_enter=fail_enter,
        fail_initialize=fail_initialize,
    )
    mcp_mod.StdioServerParameters = lambda **kwargs: kwargs

    stdio_mod = types.ModuleType("mcp.client.stdio")
    stdio_mod.stdio_client = lambda params: _FakeTransportCM(
        events, stream_tuple=("read", "write")
    )

    http_mod = types.ModuleType("mcp.client.streamable_http")
    http_mod.streamablehttp_client = lambda url, headers=None: _FakeTransportCM(
        events, stream_tuple=("read", "write", None)
    )

    client_pkg = types.ModuleType("mcp.client")
    client_pkg.stdio = stdio_mod
    client_pkg.streamable_http = http_mod

    monkeypatch.setitem(sys.modules, "mcp", mcp_mod)
    monkeypatch.setitem(sys.modules, "mcp.client", client_pkg)
    monkeypatch.setitem(sys.modules, "mcp.client.stdio", stdio_mod)
    monkeypatch.setitem(sys.modules, "mcp.client.streamable_http", http_mod)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_failed_initialize_closes_session_and_transport_in_lifo_order(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    events: list[str] = []
    _install_fake_mcp_modules(monkeypatch, events=events, fail_initialize=True)

    config = (
        MCPServerConfig(name="broken", transport="stdio", command="echo")
        if transport == "stdio"
        else MCPServerConfig(
            name="broken", transport="http", url="http://127.0.0.1:9999/mcp"
        )
    )
    manager = MCPClientManager()
    await manager._connect_server(config)

    conn = manager.servers["broken"]
    assert not conn.connected
    assert conn.error == "handshake failed"
    assert conn.session is None
    assert conn._client_cm is None
    assert events == [
        "transport.enter",
        "session.enter",
        "session.initialize",
        "session.exit",
        "transport.exit",
    ]

    # Subsequent shutdown must not re-exit already cleaned-up contexts.
    await manager.shutdown()
    assert events == [
        "transport.enter",
        "session.enter",
        "session.initialize",
        "session.exit",
        "transport.exit",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_failed_session_enter_closes_transport(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
) -> None:
    events: list[str] = []
    _install_fake_mcp_modules(monkeypatch, events=events, fail_enter=True)

    config = (
        MCPServerConfig(name="broken", transport="stdio", command="echo")
        if transport == "stdio"
        else MCPServerConfig(
            name="broken", transport="http", url="http://127.0.0.1:9999/mcp"
        )
    )
    manager = MCPClientManager()
    await manager._connect_server(config)

    conn = manager.servers["broken"]
    assert not conn.connected
    assert conn.error == "session enter failed"
    assert conn.session is None
    assert conn._client_cm is None
    assert events == [
        "transport.enter",
        "session.enter",
        "transport.exit",
    ]


@pytest.mark.asyncio
async def test_shutdown_still_exits_transport_when_session_exit_raises() -> None:
    events: list[str] = []

    class _FailingSession:
        async def __aexit__(self, exc_type, exc, tb):
            events.append("session.exit")
            raise RuntimeError("session close boom")

    conn = MCPServerConnection(
        config=MCPServerConfig(name="s1", transport="stdio", command="echo"),
        session=_FailingSession(),
        _client_cm=_FakeTransportCM(events, stream_tuple=("r", "w")),
        connected=True,
    )
    manager = MCPClientManager()
    manager.servers["s1"] = conn

    await manager.shutdown()
    assert events == ["session.exit", "transport.exit"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_error_type",
    [None, RuntimeError, asyncio.CancelledError, KeyboardInterrupt],
)
async def test_close_connection_mocked_lifecycle(session_error_type) -> None:
    order: list[str] = []
    session_error = (
        session_error_type("session exit failed") if session_error_type else None
    )

    async def close_session(*args):
        order.append("session")
        if session_error is not None:
            raise session_error

    async def close_transport(*args):
        order.append("transport")

    session = SimpleNamespace(
        __aenter__=AsyncMock(), __aexit__=AsyncMock(side_effect=close_session)
    )
    transport = SimpleNamespace(
        __aenter__=AsyncMock(), __aexit__=AsyncMock(side_effect=close_transport)
    )
    connection = MCPServerConnection(
        config=MCPServerConfig(name="mock", transport="stdio", command="unused"),
        session=session,
        _client_cm=transport,
        connected=True,
    )
    manager = MCPClientManager()

    if session_error is None:
        await manager._close_connection(connection)
    else:
        with pytest.raises(session_error_type) as raised:
            await manager._close_connection(connection)
        assert raised.value is session_error

    assert order == ["session", "transport"]
    session.__aexit__.assert_awaited_once_with(None, None, None)
    transport.__aexit__.assert_awaited_once_with(None, None, None)
    session.__aenter__.assert_not_awaited()
    transport.__aenter__.assert_not_awaited()
    assert not connection.connected
    assert connection.session is None
    assert connection._client_cm is None

    await manager._close_connection(connection)
    assert order == ["session", "transport"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_error_type,transport_error_type,suppress_errors",
    [
        (asyncio.CancelledError, RuntimeError, False),
        (asyncio.CancelledError, RuntimeError, True),
        (RuntimeError, asyncio.CancelledError, False),
        (RuntimeError, asyncio.CancelledError, True),
        (None, asyncio.CancelledError, True),
    ],
)
async def test_close_connection_preserves_cancellation_with_other_errors(
    session_error_type, transport_error_type, suppress_errors
) -> None:
    order: list[str] = []
    session_error = (
        session_error_type("session exit failed") if session_error_type else None
    )
    transport_error = transport_error_type("transport exit failed")

    async def close_session(*args):
        order.append("session")
        if session_error is not None:
            raise session_error

    async def close_transport(*args):
        order.append("transport")
        raise transport_error

    session = SimpleNamespace(__aexit__=AsyncMock(side_effect=close_session))
    transport = SimpleNamespace(__aexit__=AsyncMock(side_effect=close_transport))
    connection = MCPServerConnection(
        config=MCPServerConfig(name="mock", transport="stdio", command="unused"),
        session=session,
        _client_cm=transport,
        connected=True,
    )

    with pytest.raises(asyncio.CancelledError) as raised:
        await MCPClientManager()._close_connection(
            connection, suppress_errors=suppress_errors
        )

    expected = (
        session_error
        if isinstance(session_error, asyncio.CancelledError)
        else transport_error
    )
    assert raised.value is expected
    assert order == ["session", "transport"]
