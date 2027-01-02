"""
MCP (Model Context Protocol) Client Manager.

Provides a unified interface for connecting to multiple MCP servers
and exposing their tools as callable functions for the RepoBrain agent.

This module implements:
- Multi-server connection management
- Tool discovery and registration
- Transparent tool invocation across different transports (stdio, http, sse)
- Error handling and reconnection logic
"""

import asyncio
import json
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from repobrain_engine.config import MCPServerConfig, settings
from repobrain_engine.hub._utils import redact_secrets


def _diagnostic(message: str) -> None:
    """Keep diagnostics separate from application and protocol output."""
    print(redact_secrets(message), file=sys.stderr)


class MCPToolError(RuntimeError):
    """A failed MCP invocation, safe to report to the caller."""

    def __init__(self, message: str):
        super().__init__(redact_secrets(message))


@dataclass
class MCPTool:
    """Represents a tool discovered from an MCP server."""

    name: str
    description: str
    server_name: str
    input_schema: dict[str, Any]
    original_name: str  # Name as defined in MCP server

    def get_prefixed_name(self, prefix: str = "") -> str:
        """Get the tool name with optional prefix."""
        if prefix:
            return f"{prefix}{self.server_name}_{self.original_name}"
        return f"{self.server_name}_{self.original_name}"


@dataclass
class MCPServerConnection:
    """Represents an active connection to an MCP server."""

    config: MCPServerConfig
    session: Any = None  # ClientSession when connected
    read_stream: Any = None
    write_stream: Any = None
    tools: list[MCPTool] = field(default_factory=list)
    connected: bool = False
    error: str | None = None
    _client_cm: Any = None  # Client context manager for cleanup


class MCPClientManager:
    """
    Manages connections to multiple MCP servers and provides a unified
    interface for tool discovery and invocation.

    This class handles:
    - Loading server configurations from JSON file
    - Establishing and maintaining connections to MCP servers
    - Discovering available tools from each server
    - Creating callable wrappers for MCP tools
    - Error handling and graceful degradation

    Example usage:
        manager = MCPClientManager()
        await manager.initialize()
        tools = manager.get_all_tools_as_callables()
        result = await tools['mcp_github_create_issue'](title="Bug", body="...")
    """

    def __init__(self, config_path: str | None = None):
        """
        Initialize the MCP Client Manager.

        Args:
            config_path: Path to MCP servers configuration file.
                        Defaults to settings.MCP_SERVERS_CONFIG
        """
        self.config_path = config_path or settings.MCP_SERVERS_CONFIG
        self.servers: dict[str, MCPServerConnection] = {}
        self.tool_prefix = settings.MCP_TOOL_PREFIX
        self._initialized = False
        self._lock = asyncio.Lock()

    def _load_server_configs(self) -> list[MCPServerConfig]:
        """
        Load MCP server configurations from JSON file.

        Returns:
            List of MCPServerConfig objects
        """
        config_file = settings.resolve_path(self.config_path)

        if not config_file.exists():
            _diagnostic(f"   ⚠️ MCP config file not found: {config_file}")
            return []

        try:
            with open(config_file, "r", encoding="utf-8") as f:
                data = json.load(f)

            servers = data.get("servers", [])
            configs = []

            for server_data in servers:
                if server_data.get("enabled", True):
                    configs.append(MCPServerConfig(**server_data))

            return configs

        except json.JSONDecodeError as e:
            _diagnostic(f"   ❌ Invalid JSON in MCP config: {e}")
            return []
        except (OSError, ValueError, TypeError, AttributeError) as e:
            _diagnostic(f"   ❌ Error loading MCP config: {e}")
            return []

    async def initialize(self) -> None:
        """
        Initialize connections to all configured MCP servers.

        This method:
        1. Loads server configurations
        2. Establishes connections to each server
        3. Discovers available tools from each server
        """
        async with self._lock:
            if self._initialized:
                return

            if not settings.MCP_ENABLED:
                _diagnostic("   ℹ️ MCP integration is disabled")
                return

            _diagnostic("🔌 Initializing MCP Client Manager...")

            configs = self._load_server_configs()

            if not configs:
                _diagnostic("   ℹ️ No MCP servers configured")
                return

            for config in configs:
                await self._connect_server(config)

            connected_count = sum(1 for s in self.servers.values() if s.connected)
            total_tools = sum(len(s.tools) for s in self.servers.values())

            _diagnostic(f"   ✅ Connected to {connected_count}/{len(configs)} MCP servers")
            _diagnostic(f"   📦 Discovered {total_tools} MCP tools")

            self._initialized = True

    async def _connect_server(self, config: MCPServerConfig) -> None:
        """
        Establish connection to a single MCP server.

        Args:
            config: Server configuration
        """
        connection = MCPServerConnection(config=config)

        try:
            _diagnostic(
                f"   🔗 Connecting to MCP server: {config.name} ({config.transport})..."
            )

            if config.transport == "stdio":
                await self._connect_stdio(connection)
            elif config.transport in ("http", "streamable-http"):
                await self._connect_http(connection)
            elif config.transport == "sse":
                await self._connect_sse(connection)
            else:
                raise ValueError(f"Unsupported transport: {config.transport}")

            # Discover tools if connected
            if connection.connected and connection.session:
                await self._discover_tools(connection)
                _diagnostic(
                    f"      ✓ {config.name}: {len(connection.tools)} tools discovered"
                )

        except ImportError as e:
            connection.error = redact_secrets(f"MCP library not installed: {e}")
            _diagnostic(
                f"      ⚠️ {config.name}: MCP library not installed. Run: pip install 'mcp[cli]'"
            )
        except Exception as e:  # noqa: BLE001 - report each transport's failure independently
            connection.error = redact_secrets(e)
            _diagnostic(f"      ⚠️ {config.name}: Connection failed - {e}")

        self.servers[config.name] = connection

    async def _connect_stdio(self, connection: MCPServerConnection) -> None:
        """Connect to an MCP server using stdio transport."""
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            config = connection.config

            if not config.command:
                raise ValueError("stdio transport requires 'command' field")

            server_params = StdioServerParameters(
                command=config.command,
                args=config.args,
                env={**os.environ, **config.env},
            )

            # Create the client context
            # Note: We need to manage the async context carefully
            client_cm = stdio_client(server_params)
            read_stream, write_stream = await client_cm.__aenter__()

            connection.read_stream = read_stream
            connection.write_stream = write_stream
            connection._client_cm = client_cm  # Store for cleanup

            # Create session
            session = ClientSession(read_stream, write_stream)
            await session.__aenter__()
            connection.session = session
            await session.initialize()

            connection.connected = True

        except BaseException as e:
            await self._close_connection(connection, suppress_errors=True)
            if isinstance(e, Exception):
                connection.error = redact_secrets(e)
            raise

    async def _connect_http(self, connection: MCPServerConnection) -> None:
        """Connect to an MCP server using HTTP/Streamable HTTP transport."""
        try:
            from mcp import ClientSession
            from mcp.client.streamable_http import streamablehttp_client

            config = connection.config

            if not config.url:
                raise ValueError("http transport requires 'url' field")

            # Create the client context
            client_cm = streamablehttp_client(config.url, headers=config.headers)
            read_stream, write_stream, _ = await client_cm.__aenter__()

            connection.read_stream = read_stream
            connection.write_stream = write_stream
            connection._client_cm = client_cm

            # Create session
            session = ClientSession(read_stream, write_stream)
            await session.__aenter__()
            connection.session = session
            await session.initialize()

            connection.connected = True

        except BaseException as e:
            await self._close_connection(connection, suppress_errors=True)
            if isinstance(e, Exception):
                connection.error = redact_secrets(e)
            raise

    async def _connect_sse(self, connection: MCPServerConnection) -> None:
        """Connect to an MCP server using SSE transport."""
        # SSE is similar to HTTP but uses different client
        # For now, we'll use the same approach as HTTP
        # The MCP SDK handles the transport details
        await self._connect_http(connection)

    async def _discover_tools(self, connection: MCPServerConnection) -> None:
        """
        Discover available tools from a connected MCP server.

        Args:
            connection: Active server connection
        """
        if not connection.session:
            return

        try:
            # A server may split tools/list into pages. Follow `nextCursor` until the
            # last page (a missing cursor ends the list) so no tool is dropped.
            # Cursors are opaque strings, so an empty-string cursor is still a
            # continuation and must be followed like any other.
            tools_response = await connection.session.list_tools()
            seen_cursors: set = set()

            while True:
                for tool in tools_response.tools:
                    mcp_tool = MCPTool(
                        name=tool.name,
                        description=tool.description or "No description provided",
                        server_name=connection.config.name,
                        input_schema=tool.inputSchema
                        if hasattr(tool, "inputSchema")
                        else {},
                        original_name=tool.name,
                    )
                    connection.tools.append(mcp_tool)

                cursor = getattr(tools_response, "nextCursor", None)
                if cursor is None or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)
                tools_response = await connection.session.list_tools(cursor=cursor)

        except Exception as e:  # noqa: BLE001 - report transport-specific discovery errors
            _diagnostic(f"      ⚠️ Error discovering tools: {e}")

    def get_all_tools(self) -> list[MCPTool]:
        """
        Get all discovered tools from all connected servers.

        Returns:
            List of all MCPTool objects
        """
        all_tools = []
        for connection in self.servers.values():
            if connection.connected:
                all_tools.extend(connection.tools)
        return all_tools

    def _tool_bindings(self) -> dict[str, tuple[MCPServerConnection, MCPTool]]:
        """Keep known tools addressable so a lost connection has its own diagnostic."""
        return {
            tool.get_prefixed_name(self.tool_prefix): (connection, tool)
            for connection in self.servers.values()
            for tool in connection.tools
        }

    def get_all_tools_as_callables(self) -> dict[str, Callable[..., Any]]:
        """Advertise only tools on connected servers."""
        return {
            name: self._create_tool_wrapper(connection, tool)
            for name, (connection, tool) in self._tool_bindings().items()
            if connection.connected
        }

    def _create_tool_wrapper(
        self, connection: MCPServerConnection, tool: MCPTool
    ) -> Callable[..., Any]:
        """
        Create a callable wrapper for an MCP tool.

        Args:
            connection: Server connection containing the tool
            tool: Tool metadata

        Returns:
            Async callable function that invokes the MCP tool
        """

        async def tool_wrapper(**kwargs) -> Any:
            if not connection.connected or not connection.session:
                raise MCPToolError(f"MCP server '{connection.config.name}' is not connected")

            try:
                result = await connection.session.call_tool(
                    tool.original_name, arguments=kwargs
                )
            except Exception as exc:  # noqa: BLE001 - sanitize all transport failures at this boundary
                raise MCPToolError(f"Error calling MCP tool '{tool.original_name}': {exc}") from None

            structured = getattr(result, "structuredContent", None)
            if result.isError:
                detail = "\n".join(item.text for item in result.content if hasattr(item, "text"))
                if not detail and structured:
                    detail = json.dumps(structured, ensure_ascii=False)
                raise MCPToolError(detail or f"MCP tool '{tool.original_name}' failed without a diagnostic")

            if result.content:
                contents = []
                for content in result.content:
                    if hasattr(content, "text"):
                        contents.append(content.text)
                    elif hasattr(content, "data"):
                        contents.append(f"[Binary data: {len(content.data)} bytes]")
                return "\n".join(contents) if contents else str(result)
            return structured if structured is not None else str(result)

        # Set function metadata for agent tool discovery
        tool_wrapper.__name__ = tool.get_prefixed_name(self.tool_prefix)
        tool_wrapper.mcp_tool = tool
        tool_wrapper.__doc__ = f"""[MCP:{connection.config.name}] {tool.description}

Server: {connection.config.name}
Original Name: {tool.original_name}
Transport: {connection.config.transport}

Input Schema:
{json.dumps(tool.input_schema, indent=2) if tool.input_schema else "No schema defined"}
"""

        return tool_wrapper

    def get_tool_descriptions(self) -> str:
        """
        Get formatted descriptions of all available MCP tools.

        Returns:
            Formatted string with tool descriptions for prompt injection
        """
        descriptions = []

        for connection in self.servers.values():
            if not connection.connected:
                continue

            for tool in connection.tools:
                prefixed_name = tool.get_prefixed_name(self.tool_prefix)
                desc = tool.description.strip().replace("\n", " ")
                descriptions.append(
                    f"- {prefixed_name} [MCP:{connection.config.name}]: {desc}"
                )

        return "\n".join(descriptions)

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> tuple[bool, Any]:
        """
        Call an MCP tool by its prefixed name.

        Args:
            tool_name: The prefixed tool name
            arguments: Tool arguments

        Returns:
            Tuple of (success, result)
        """
        binding = self._tool_bindings().get(tool_name)
        if binding is None:
            return False, redact_secrets(f"Tool '{tool_name}' not found")

        invoke = self._create_tool_wrapper(*binding)
        try:
            result = await invoke(**arguments)
            return True, result
        except MCPToolError as exc:
            return False, str(exc)

    async def _close_connection(
        self, connection: MCPServerConnection, *, suppress_errors: bool = False
    ) -> None:
        """Close entered session and transport contexts in LIFO order."""
        session = connection.session
        client_cm = connection._client_cm
        connection.session = None
        connection._client_cm = None
        connection.read_stream = None
        connection.write_stream = None
        connection.connected = False

        # Capture BaseException as well so cancellation during the session exit
        # does not skip closing the transport. Cancellation must still propagate.
        errors: list[BaseException] = []
        for context in (session, client_cm):
            if context is not None:
                try:
                    await context.__aexit__(None, None, None)
                except BaseException as exc:  # noqa: BLE001 - finish cleanup before re-raising cancellation
                    errors.append(exc)

        if errors:
            # Prefer cancellation or another BaseException over an ordinary error,
            # otherwise preserve the first error in cleanup order.
            first_error = next(
                (exc for exc in errors if not isinstance(exc, Exception)), errors[0]
            )
            if not suppress_errors or not isinstance(first_error, Exception):
                raise first_error

    async def shutdown(self) -> None:
        """
        Gracefully close all MCP server connections.
        """
        _diagnostic("🔌 Shutting down MCP connections...")

        # Last opened, first closed: any other order cancels the calling task.
        for name, connection in reversed(self.servers.items()):
            try:
                await self._close_connection(connection)
                _diagnostic(f"   ✓ Disconnected from {name}")
            except Exception as e:  # noqa: BLE001 - continue closing other transports
                _diagnostic(f"   ⚠️ Error disconnecting from {name}: {e}")

        self.servers.clear()
        self._initialized = False

    def get_status(self) -> dict[str, Any]:
        """
        Get status information about all MCP servers.

        Returns:
            Dictionary with status information
        """
        return {
            "enabled": settings.MCP_ENABLED,
            "initialized": self._initialized,
            "servers": {
                name: {
                    "connected": conn.connected,
                    "transport": conn.config.transport,
                    "tools_count": len(conn.tools),
                    "error": conn.error,
                }
                for name, conn in self.servers.items()
            },
        }


# Synchronous wrapper for use in non-async contexts
class MCPClientManagerSync:
    """
    Synchronous wrapper for MCPClientManager.

    Provides blocking methods for environments that don't support async/await.
    """

    def __init__(self, config_path: str | None = None):
        self._async_manager = MCPClientManager(config_path)
        self._loop: asyncio.AbstractEventLoop | None = None

    def _get_loop(self) -> tuple[asyncio.AbstractEventLoop, bool]:
        """Get or create an event loop.

        Returns:
            Tuple of the event loop and whether the current thread already
            has a running loop.
        """
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is not None:
            # Avoid calling run_until_complete on a running loop, which raises
            # RuntimeError. Use a separate loop (via a new thread) instead.
            return running_loop, True

        if self._loop is None or self._loop.is_closed():
            self._loop = asyncio.new_event_loop()

        return self._loop, False

    def _run_in_new_thread(self, coro: Awaitable[Any]) -> Any:
        """Run a coroutine in a new event loop on a dedicated thread.

        Args:
            coro: Coroutine to execute.

        Returns:
            Result of the coroutine.

        Raises:
            Exception: Any exception raised by the coroutine.
        """
        import threading

        result: dict[str, Any] = {}

        def runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                result["value"] = loop.run_until_complete(coro)
            except Exception as exc:  # noqa: BLE001 - re-raised on the calling thread
                result["error"] = exc
            finally:
                loop.close()

        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        thread.join()

        if "error" in result:
            raise result["error"]

        return result.get("value")

    def initialize(self) -> None:
        """Initialize MCP connections synchronously."""
        loop, running = self._get_loop()
        if running:
            self._run_in_new_thread(self._async_manager.initialize())
            return
        loop.run_until_complete(self._async_manager.initialize())

    def get_all_tools_as_callables(self) -> dict[str, Callable[..., Any]]:
        """Get all tools as sync-wrapped callables."""
        async_callables = self._async_manager.get_all_tools_as_callables()
        sync_callables = {}

        for name, async_fn in async_callables.items():

            def make_sync_wrapper(afn):
                def sync_wrapper(**kwargs):
                    loop, running = self._get_loop()
                    if running:
                        return self._run_in_new_thread(afn(**kwargs))
                    return loop.run_until_complete(afn(**kwargs))

                sync_wrapper.__name__ = afn.__name__
                sync_wrapper.__doc__ = afn.__doc__
                return sync_wrapper

            sync_callables[name] = make_sync_wrapper(async_fn)

        return sync_callables

    def get_tool_descriptions(self) -> str:
        """Get tool descriptions."""
        return self._async_manager.get_tool_descriptions()

    def shutdown(self) -> None:
        """Shutdown connections."""
        loop, running = self._get_loop()
        if running:
            self._run_in_new_thread(self._async_manager.shutdown())
            return
        loop.run_until_complete(self._async_manager.shutdown())

    def get_status(self) -> dict[str, Any]:
        """Get status information."""
        return self._async_manager.get_status()
