"""RepoBrain Knowledge Hub — MCP Server.

Expose local evidence through `get_context` and single-workspace Q&A and
refresh through `ask_project` and `refresh_project`. In --project mode
only the read-only evidence tool is exposed.

Usage (stdio transport):
    python -m repobrain_engine.hub.mcp_server --workspace /path/to/project

Or via the installed entry-point:
    rb-mcp --workspace /path/to/project

Then configure in Claude Code's MCP settings (~/.claude/mcp.json):
    {
      "mcpServers": {
        "repobrain": {
          "command": "rb-mcp",
          "args": ["--workspace", "/path/to/your/project"]
        }
      }
    }
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from repobrain_engine.config import use_workspace_settings
from repobrain_engine.hub._utils import redact_secrets as _redact_secrets


class RepoBrainMCP(FastMCP):
    """Reject unexpected tool arguments, including workspace overrides."""

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema["additionalProperties"] = False
        return tools

    async def call_tool(self, name: str, arguments: dict):
        for tool in await super().list_tools():
            if tool.name != name:
                continue
            unexpected = set(arguments) - set(tool.inputSchema["properties"])
            if unexpected:
                label = "refresh" if name == "refresh_project" else name
                raise ValueError(
                    f"Unsupported {label} argument(s): " + ", ".join(sorted(unexpected))
                )
            break
        return await super().call_tool(name, arguments)


def _package_version() -> str:
    """Return the installed engine package version when available."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("repobrain-engine")
    except PackageNotFoundError:
        from repobrain_engine import __version__

        return __version__


def _mcp_log_path() -> Path:
    """Return the user-visible log path for rb-mcp startup/tool errors."""
    data_dir = os.environ.get("CLAUDE_PLUGIN_DATA_DIR", "").strip()
    if data_dir:
        base = Path(data_dir).expanduser()
    else:
        base = Path.home() / ".claude" / "plugins" / "data" / "repobrain-repobrain"
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base / "rb-mcp.log"


def _log_mcp_event(message: str) -> Path:
    """Append a small diagnostic event without including environment values."""
    log_path = _mcp_log_path()
    timestamp = datetime.now(timezone.utc).isoformat()
    clean = _redact_secrets(message).replace("\n", " ").replace("\r", " ")
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(f"{timestamp} {clean}\n")
    return log_path


def _format_tool_error(tool_name: str, exc: Exception) -> str:
    """Return a user-actionable MCP tool error."""
    message = _redact_secrets(str(exc) or exc.__class__.__name__)
    log_path = _log_mcp_event(f"{tool_name} failed: {exc.__class__.__name__}: {message}")

    if "No LLM configured" in message:
        return (
            "Error: No LLM configured for this project. Run "
            "`/repobrain:rb-setup` (Claude Code) or `/rb-setup` (Codex CLI), "
            "restart the host once so rb-mcp reloads the project environment, "
            "then rerun this command."
        )
    if "Project initialization failed" in message:
        return f"Error: {message}"
    return (
        f"Error: {tool_name} failed: {message}\n"
        f"Diagnostic log: {log_path}"
    )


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


async def _workspace_for_request(fallback: Path, ctx: Context | None) -> Path:
    """Only auto-detected workspaces consult client roots. Never cache a session root."""
    if ctx is None:
        return fallback
    session = ctx.request_context.session
    params = session.client_params
    if params is None or params.capabilities.roots is None:
        return fallback
    result = await session.list_roots()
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


def serve(workspace: Path, *, discover_roots: bool = False, project: str | None = None) -> None:
    """Start a stdio server with its workspace or manifest bound at startup."""
    _log_mcp_event(f"starting rb-mcp workspace={workspace}")
    instructions = (
        "Use get_context to retrieve local code evidence. Supply relevant symbols, "
        "paths or error fragments together. Expand returned references only as needed."
    )
    if project is None:
        instructions += (
            " Use ask_project for a separate model-generated answer. "
            "Use refresh_project to update the knowledge base when requested. "
            "Use extract_pitfalls to preview Git lessons and log_mistake to record a verified fix. "
            "Use record_pitfall, record_decision, and check_guardrails to manage "
            "and verify living project knowledge. Use diagnose_living_knowledge to inspect "
            "store integrity and freshness without writing."
        )
    mcp = RepoBrainMCP("RepoBrain Knowledge Hub", instructions=instructions)

    async def resolve(ctx: Context | None) -> Path:
        if project is not None or not discover_roots:
            return workspace
        try:
            return await _workspace_for_request(workspace, ctx)
        except Exception as exc:
            raise ValueError(_format_tool_error("roots/list", exc)) from None

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def get_context(
        ctx: Context,
        task: str = "",
        anchors: list[str] | None = None,
        files: list[str] | None = None,
        repos: list[str] | None = None,
        expand: list[str] | None = None,
        impact: bool = False,
        budget: int = 6000,
        schema: str = "context.v1",
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve source evidence locally without calling a model or refreshing.

        Use task for a natural-language search, or provide exact anchors to
        search those strings instead of task keywords. Qualify file hints as
        repo:path when searching multiple repositories. Use repos to narrow
        the configured scope and impact to trace dependents. The result budget
        accepts 512 to 100000 JSON characters (default 6000).
        Select schema="context.v2" to reuse published model knowledge without
        a new model call. Pass a returned cursor with unchanged inputs for
        additional repository details, evidence or deeper relationships.

        Search: {"anchors": ["get_origin"], "files": ["api:app.py"]}
        Expand: {"expand": ["<returned ref>"], "repos": ["api"]}

        Replace <returned ref> with a reference from the search result. Expand
        in a separate request. Do not include task, anchors, files or impact
        with expand; repos can still narrow its scope. Inspect partial results
        before drawing conclusions.
        """
        from repobrain_engine.hub.context_pipeline import query_context

        target = await resolve(ctx)
        try:
            return await asyncio.to_thread(
                query_context, target, task=task, anchors=anchors, files=files,
                project=project, repos=repos, expand=expand, impact=impact,
                budget=budget, discover=False, schema=schema, cursor=cursor,
            )
        except Exception as exc:  # MCP errors must not expose private diagnostics.
            raise ValueError(_format_tool_error("get_context", exc)) from None

    async def ask_project(question: str, ctx: Context) -> str:
        """Answer a question about the project using the knowledge hub.

        Searches the codebase, reads actual source files, checks git history,
        and synthesizes a grounded answer with file paths and line numbers.

        Args:
            question: Natural language question about the project, e.g.
                "Where is the authentication logic?",
                "Why was the JWT migration done?",
                "What does the Scanner class do?"

        Returns:
            Grounded answer with file paths, line numbers, and context.
        """
        from repobrain_engine.hub.pipeline import ask_pipeline

        target = await resolve(ctx)
        with ExitStack() as scope:
            try:
                scope.enter_context(use_workspace_settings(target))
                return await ask_pipeline(target, question)
            except Exception as exc:  # noqa: BLE001
                return _format_tool_error("ask_project", exc)

    async def refresh_project(full: bool = False, ctx: Context = None) -> str:
        """Automatically build, update or resume the project knowledge base.

        Run this after significant code changes to keep the knowledge base
        up to date. RepoBrain chooses the necessary work and continues matching
        unfinished tasks automatically. Use full=True to force a new full build.

        Args:
            full: If True, start a complete rebuild instead of automatic updating.

        Returns:
            Confirmation message with updated file paths.
        """
        from repobrain_engine.hub.pipeline import refresh_pipeline

        target = await resolve(ctx)
        with ExitStack() as scope:
            try:
                scope.enter_context(use_workspace_settings(target))
                status = await refresh_pipeline(target, full=full)
                from repobrain_engine.hub.refresh_result import format_refresh_result

                summary = format_refresh_result(status)
                if status.overall_status != "success" or status.mode == "noop":
                    return summary
                from repobrain_engine.hub.storage import knowledge_root

                rb_dir = knowledge_root(target)
                return (
                    f"{summary}\n"
                    f"  {rb_dir / 'conventions.md'}\n"
                    f"  {rb_dir / 'structure.md'}"
                )
            except Exception as exc:  # noqa: BLE001
                return _format_tool_error("refresh_project", exc)

    async def record_pitfall(
        title: str,
        symptom: str,
        prevention_rule: str,
        root_cause: str = "",
        scope: list[str] | None = None,
        anchors: list[str | dict[str, Any]] | None = None,
        terms: list[str] | None = None,
        expires_at: str | None = None,
        pitfall_id: str | None = None,
        forbidden_regex: str | None = None,
        scope_glob: list[str] | None = None,
        exclude_glob: list[str] | None = None,
        case_sensitive: bool = True,
        guardrail_message: str | None = None,
        dry_run: bool = False,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Record a project pitfall in .repobrain/pitfalls.jsonl.

        Merges matching recurrences and automatically graduates a fresh, confident pitfall to a
        hard guardrail in .repobrain/guardrails.json on its second occurrence
        (or immediately when an explicit forbidden_regex/scope_glob is given).

        Anchors accept workspace-relative strings ("path", "path:line",
        "path:start-end") or objects with file, line, end_line, quote, symbol.

        Returns the verified pitfall record plus recording metadata
        (action, match, similarity, escalated), recurrence_count, status, and
        guardrail. Includes confidence, decay_factor, promotion_eligible,
        promotion_reason, match_score and match_reason. Set dry_run to preview
        the result without changing any files.
        """
        from repobrain_engine.hub.living_knowledge import (
            record_pitfall as _record_pitfall,
        )

        target = await resolve(ctx)

        def _run() -> dict[str, Any]:
            with use_workspace_settings(target):
                return _record_pitfall(
                    target,
                    title=title,
                    symptom=symptom,
                    prevention_rule=prevention_rule,
                    root_cause=root_cause,
                    scope=scope,
                    anchors=anchors,
                    terms=terms,
                    expires_at=expires_at,
                    pitfall_id=pitfall_id,
                    forbidden_regex=forbidden_regex,
                    scope_glob=scope_glob,
                    exclude_glob=exclude_glob,
                    case_sensitive=case_sensitive,
                    guardrail_message=guardrail_message,
                    dry_run=dry_run,
                )

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:  # MCP errors must not expose private diagnostics.
            raise ValueError(_format_tool_error("record_pitfall", exc)) from None

    async def record_decision(
        decision: str,
        rationale: str,
        title: str | None = None,
        invariants: list[str] | None = None,
        scope: list[str] | None = None,
        anchors: list[str | dict[str, Any]] | None = None,
        expires_at: str | None = None,
        decision_id: str | None = None,
        also_append_log_md: bool = True,
        dry_run: bool = False,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Record an architectural decision in .repobrain/decisions.jsonl.

        Upserts by decision_id (or deterministic id derived from title and
        decision) and mirrors new entries into .repobrain/decisions/log.md
        when also_append_log_md is true. Set dry_run to preview without writing.

        Anchors accept workspace-relative strings ("path", "path:line",
        "path:start-end") or objects with file, line, end_line, quote, symbol.

        Returns the verified decision record plus recording metadata
        (action: created/updated, log_md).
        """
        from repobrain_engine.hub.living_knowledge import (
            record_decision as _record_decision,
        )

        target = await resolve(ctx)

        def _run() -> dict[str, Any]:
            with use_workspace_settings(target):
                return _record_decision(
                    target,
                    decision=decision,
                    rationale=rationale,
                    title=title,
                    invariants=invariants,
                    scope=scope,
                    anchors=anchors,
                    expires_at=expires_at,
                    decision_id=decision_id,
                    also_append_log_md=also_append_log_md,
                    dry_run=dry_run,
                )

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:  # MCP errors must not expose private diagnostics.
            raise ValueError(_format_tool_error("record_decision", exc)) from None

    async def extract_pitfalls(
        since: str | None = None, limit: int = 50, ctx: Context = None,
    ) -> dict[str, Any]:
        """Preview matched mistakes from fixes, reverts and test-backed changes without writing.
        since accepts a Git date. limit bounds non-merge commits scanned (1–500).
        """
        from repobrain_engine.hub.pitfall_extraction import extract_pitfalls as extract

        target = await resolve(ctx)

        def _run() -> dict[str, Any]:
            with use_workspace_settings(target):
                return extract(target, since=since, limit=limit)

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            raise ValueError(_format_tool_error("extract_pitfalls", exc)) from None

    async def log_mistake(
        from_diff: str | None = None,
        from_commit: str | None = None,
        test_failure: str | None = None,
        dry_run: bool = False,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Record one corrected mistake and its executable guardrail.

        Choose from_diff ('staged' or 'working') or from_commit (SHA or HEAD).
        Include an optional test_failure summary. Use dry_run to preview.
        """
        from repobrain_engine.hub.pitfall_extraction import log_mistake as record

        target = await resolve(ctx)

        def _run() -> dict[str, Any]:
            with use_workspace_settings(target):
                return record(target, from_diff=from_diff, from_commit=from_commit,
                              test_failure=test_failure, dry_run=dry_run)

        try:
            return await asyncio.to_thread(_run)
        except (ValueError, RuntimeError, OSError) as exc:
            raise ValueError(_format_tool_error("log_mistake", exc)) from None

    async def rebaseline_anchors(
        record_id: str | None = None,
        all_stale: bool = False,
        kind: str | None = None,
        dry_run: bool = True,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Preview SHA-256 updates by record_id or all_stale. Use dry_run=false only
        after reviewing refactors. Optional kind selects pitfall or decision.
        """
        from repobrain_engine.hub.living_knowledge import rebaseline_stale_anchors

        target = await resolve(ctx)

        def _run() -> dict[str, Any]:
            with use_workspace_settings(target):
                return rebaseline_stale_anchors(
                    target, record_id=record_id, all_stale=all_stale, kind=kind, dry_run=dry_run,
                )

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            raise ValueError(_format_tool_error("rebaseline_anchors", exc)) from None

    async def diagnose_living_knowledge(ctx: Context = None) -> dict[str, Any]:
        """Report local store integrity, schema, freshness, duplicate and guardrail warnings."""
        from repobrain_engine.hub.living_knowledge import diagnose_living_knowledge as diagnose

        target = await resolve(ctx)

        def _run() -> dict[str, Any]:
            with use_workspace_settings(target):
                return diagnose(target)

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:  # Match the other MCP tools' private error handling.
            raise ValueError(_format_tool_error("diagnose_living_knowledge", exc)) from None

    async def check_guardrails(
        target_paths: list[str] | None = None,
        include_drifted: bool = True,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Scan the workspace against graduated and manual RepoBrain guardrails.

        Optionally restrict scanning to specific workspace-relative
        target_paths. Set include_drifted=False to skip guardrails whose
        source pitfall anchors have drifted.

        Returns structured JSON with status ("PASS"/"FAIL"), passed,
        exit_code, checked_guardrails, checked_files, violations (with file,
        line, snippet, prevention_rule, message), and warnings.
        """
        from repobrain_engine.hub.living_knowledge import (
            check_guardrails as _check_guardrails,
        )

        target = await resolve(ctx)

        def _run() -> dict[str, Any]:
            with use_workspace_settings(target):
                return dict(
                    _check_guardrails(
                        target,
                        target_paths=target_paths,
                        include_drifted=include_drifted,
                    )
                )

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:  # MCP errors must not expose private diagnostics.
            raise ValueError(_format_tool_error("check_guardrails", exc)) from None

    if project is None:
        mcp.tool()(ask_project)
        mcp.tool()(refresh_project)
        mcp.tool()(record_pitfall)
        mcp.tool()(log_mistake)
        mcp.tool()(record_decision)
        mcp.tool()(rebaseline_anchors)
        mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))(extract_pitfalls)
        mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))(check_guardrails)
        mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))(diagnose_living_knowledge)
    mcp.run(transport="stdio")


def main() -> None:
    """Entry point for rb-mcp CLI command."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="rb-mcp",
        description="RepoBrain Knowledge Hub MCP server (stdio transport)",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--project",
        type=Path,
        help=(
            "Server-managed repository manifest. Its directory becomes the "
            "workspace and only get_context is available."
        ),
    )
    scope.add_argument(
        "--workspace",
        default=None,
        help=(
            "Project root directory. Resolution order: this flag, "
            "WORKSPACE_PATH, the nearest parent of the current directory "
            "containing .env or .git, then the current directory. Without "
            "this flag or WORKSPACE_PATH the server may use the single root "
            "the MCP client offers. Use this flag or --project when discovery "
            "picks the wrong checkout."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {_package_version()}",
    )
    args = parser.parse_args()

    try:
        if args.project is not None:
            manifest = args.project.expanduser().resolve()
            if not manifest.is_file():
                raise ValueError(f"project manifest is not a file: {manifest}")
            serve(manifest.parent, project=str(manifest))
            return

        workspace = _resolve_workspace(args.workspace)
        if not workspace.is_dir():
            raise RuntimeError(f"workspace is not a directory: {workspace}")
        pinned = _usable(args.workspace) or _usable(os.environ.get("WORKSPACE_PATH"))
        serve(workspace, discover_roots=not pinned)
    except Exception as exc:  # noqa: BLE001
        message = _redact_secrets(str(exc) or exc.__class__.__name__)
        log_path = _log_mcp_event(f"fatal startup error: {exc.__class__.__name__}: {message}")
        print(f"Error: rb-mcp failed to start: {message}", file=sys.stderr)
        print(f"Diagnostic log: {log_path}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
