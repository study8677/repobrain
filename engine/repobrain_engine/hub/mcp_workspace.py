"""Resolve the startup workspace and select an MCP client root per request."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from mcp.server.fastmcp import Context


def _usable(value: str | None) -> bool:
    """Ignore empty inputs and unexpanded host placeholders."""
    return bool(value and value.strip() and "${" not in value)


def _resolve_workspace(workspace: str | None) -> Path:
    """Resolve workspace path from argument, env, or upward-scan from cwd.

    Resolution order:
      1. --workspace argument (if usable)
      2. WORKSPACE_PATH env var (if usable)
      3. Walk up from cwd looking for a `.env` or `.git` marker — the
         common signature of a project root. This rescues cases where an
         MCP host doesn't substitute variables and spawns the server from
         a non-project cwd (cache dir, /, etc.).
      4. cwd as last resort.

    Treats values containing un-expanded `${...}` placeholders as missing.
    """
    if _usable(workspace):
        resolved = Path(workspace).expanduser().resolve()
        print(f"[rb-mcp] workspace from --arg: {resolved}", file=sys.stderr)
        return resolved
    env = os.environ.get("WORKSPACE_PATH", "")
    if _usable(env):
        resolved = Path(env).expanduser().resolve()
        print(f"[rb-mcp] workspace from WORKSPACE_PATH env: {resolved}", file=sys.stderr)
        return resolved

    cwd = Path.cwd().resolve()
    for d in [cwd, *cwd.parents]:
        if (d / ".env").is_file() or (d / ".git").exists():
            print(
                f"[rb-mcp] workspace auto-detected by scanning up from cwd ({cwd}): {d}",
                file=sys.stderr,
            )
            return d
    print(f"[rb-mcp] workspace fallback to cwd (no .env/.git found upward): {cwd}", file=sys.stderr)
    return cwd


def _root_uri_to_path(uri: str) -> Path | None:
    """Accept local, absolute file URIs, including Windows drive letters."""
    from urllib.parse import urlparse
    from urllib.request import url2pathname

    parsed = urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return None
    path = Path(url2pathname(parsed.path))
    return path.resolve() if path.is_absolute() else None


async def _workspace_for_request(fallback: Path, ctx: Context | None, timeout: float) -> Path:
    """Only auto-detected workspaces consult client roots. Never cache a session root."""
    if ctx is None:
        return fallback
    session = ctx.request_context.session
    params = session.client_params
    if params is None or params.capabilities.roots is None:
        return fallback
    try:
        result = await asyncio.wait_for(session.list_roots(), timeout=timeout)
    except asyncio.TimeoutError:
        raise ValueError(
            "MCP roots/list timed out. Start rb-mcp with --workspace to select a repository."
        ) from None
    if not result.roots:
        return fallback
    roots = {_root_uri_to_path(str(root.uri)) for root in result.roots}
    if len(roots) != 1:
        raise ValueError(
            "Ambiguous MCP roots. Start rb-mcp with --workspace for one repository "
            "or --project for a repository manifest."
        )
    root = roots.pop()
    if root is None or not root.is_dir():
        raise ValueError("MCP root must be an existing local directory. Specify --workspace.")
    return root
