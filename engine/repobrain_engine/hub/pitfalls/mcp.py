"""Register advisory knowledge tools for a single MCP workspace."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .. import living_knowledge as knowledge
from .. import pitfall_extraction as extraction


def register_knowledge_tools(mcp: FastMCP, invoke: Callable[..., Awaitable[dict[str, Any]]]) -> None:
    """Expose explicit schemas while sharing the server's workspace and error handling."""
    read_only = ToolAnnotations(readOnlyHint=True)

    @mcp.tool(annotations=read_only)
    async def list_pitfalls(
        query: str = "",
        paths: list[str] | None = None,
        symbols: list[str] | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=100)] = 10,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """List advisory pitfalls, including one-off reports, ranked by freshness and relevance.

        Filter by task, workspace paths or symbols. Limit accepts 1 to 100 records.
        """
        return await invoke(
            "list_pitfalls",
            ctx,
            knowledge.list_pitfalls,
            query=query,
            paths=paths,
            symbols=symbols,
            limit=limit,
        )

    @mcp.tool()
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
        dry_run: bool = False,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Record an advisory lesson or preview it with dry_run. Recurring lessons appear in context.

        Anchors accept path:line or objects with file, line, end_line, quote and symbol.
        Returns recurrence_count, confidence, decay_factor, match_score and match_reason.
        """
        return await invoke(
            "record_pitfall",
            ctx,
            knowledge.record_pitfall,
            title=title,
            symptom=symptom,
            prevention_rule=prevention_rule,
            root_cause=root_cause,
            scope=scope,
            anchors=anchors,
            terms=terms,
            expires_at=expires_at,
            pitfall_id=pitfall_id,
            dry_run=dry_run,
        )

    @mcp.tool()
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
        """Record or update a decision by ID. Mirror new decisions in decisions/log.md by default."""
        return await invoke(
            "record_decision",
            ctx,
            knowledge.record_decision,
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

    @mcp.tool(annotations=read_only)
    async def extract_pitfalls(
        since: str | None = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=extraction.MAX_COMMITS)] = 50,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Preview lessons from recent Git corrections without writing. Limit accepts 1 to 500 commits."""
        return await invoke("extract_pitfalls", ctx, extraction.extract_pitfalls, since=since, limit=limit)

    @mcp.tool()
    async def log_mistake(
        from_diff: Literal["staged", "working"] | None = None,
        from_commit: str | None = None,
        test_failure: str | None = None,
        dry_run: bool = False,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Capture a draft from a staged or working diff or a single commit. Set dry_run to preview."""
        return await invoke(
            "log_mistake",
            ctx,
            extraction.log_mistake,
            from_diff=from_diff,
            from_commit=from_commit,
            test_failure=test_failure,
            dry_run=dry_run,
        )

    @mcp.tool()
    async def rebaseline_anchors(
        record_id: str | None = None,
        all_stale: bool = False,
        kind: Literal["pitfall", "decision"] | None = None,
        dry_run: bool = True,
        ctx: Context = None,
    ) -> dict[str, Any]:
        """Preview source anchor changes by ID or all_stale. Set dry_run=false after review to apply."""
        return await invoke(
            "rebaseline_anchors",
            ctx,
            knowledge.rebaseline_stale_anchors,
            record_id=record_id,
            all_stale=all_stale,
            kind=kind,
            dry_run=dry_run,
        )

    @mcp.tool(annotations=read_only)
    async def diagnose_living_knowledge(ctx: Context = None) -> dict[str, Any]:
        """Inspect store integrity, duplicates, expiry and anchor drift without writing."""
        return await invoke("diagnose_living_knowledge", ctx, knowledge.diagnose_living_knowledge)
