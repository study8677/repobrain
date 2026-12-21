"""Ask pipeline — answer questions about the project.

Orchestrates version selection, host-runner / provider execution, and
agent-doc routing. Context builders live in :mod:`ask_context` and code
retrieval helpers live in :mod:`ask_retrieval`.
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from repobrain_engine._answer_format import WORKSPACE_CHANGE_SUFFIX
from repobrain_engine.hub.ask_context import (  # noqa: F401
    _build_ask_context,
    _build_graph_skill_context,
    _build_workspace_health_notices,
    _count_commit_lag,
    _get_refresh_commit_lag,
    _is_structure_query,
    _host_routing_map,
    _iter_agent_docs,
    _load_degraded_status_modules,
    _load_project_context,
    _match_to_known_modules,
    _parse_router_output,
    _prepend_reader_failure_banner,
    _prepend_workspace_health_notices,
    _read_context_file,
    _structured_artifacts_available,
)
from repobrain_engine.hub._providers import (
    get_provider_chain,
    is_retryable_provider_error as _is_retryable_ask_error,
    run_with_provider_failover,
)
from repobrain_engine.hub._utils import api_concurrency, redact_secrets
from repobrain_engine.hub.ask_documents import host_knowledge
from repobrain_engine.hub.ask_evidence import answer_from_context
from repobrain_engine.hub.ask_readers import answer_from_documents
from repobrain_engine.hub.ask_result import AnswerResult, as_answer
from repobrain_engine.hub.ask_execution import (  # noqa: F401 - existing direct callers
    _consume_stream_events,
    _get_ask_retry_config,
    _run_with_optional_stream,
)
from repobrain_engine.hub.ask_retrieval import (  # noqa: F401
    _build_retrieval_semantic_answer,
    _extract_blueprints_from_app,
    _extract_identifiers,
    _find_call_sites,
    _find_function_defs,
    _find_shell_call_sites,
    _find_shell_function_defs,
    _iter_python_files,
    _iter_shell_files,
)
from repobrain_engine.hub.storage import control_root
from repobrain_engine.hub.working_context import (
    collect_working_context,
    current_working_context,
    use_working_context,
)


def _settings_scope(runner_settings: object):
    """Bind a profile's settings for one answer, or keep the configured ones."""
    from contextlib import nullcontext

    from repobrain_engine.config import use_request_settings

    if runner_settings is None:
        return nullcontext()
    return use_request_settings(runner_settings)


async def ask_pipeline(workspace: Path, question: str) -> str:
    """Public Markdown API for existing programmatic callers and MCP."""
    return str(await ask_result(workspace, question))


async def ask_result(
    workspace: Path,
    question: str,
    *,
    runner_settings: object = None,
) -> AnswerResult:
    """Pin committed background knowledge while answering against current code.

    Args:
        workspace: Project workspace to answer about.
        question: Question to answer.
        runner_settings: Optional request-local settings that replace the
            configured ones for this answer only (``rb-ask --profile``). The
            knowledge generation is still selected with the unchanged workspace
            settings, so a profiled call reads the same generation as a call
            without a profile.
    """
    from repobrain_engine.config import get_settings
    from repobrain_engine.hub.refresh_lifecycle import generation_config
    from repobrain_engine.hub.storage import use_knowledge_root
    from repobrain_engine.hub.versions import (
        has_generations,
        is_ancestor,
        select_ask_generation,
        workspace_head,
    )

    workspace = workspace.expanduser().resolve()
    base_settings = get_settings()
    head_sha = workspace_head(workspace)
    versioned = has_generations(workspace)
    if not versioned and head_sha is None:
        with _settings_scope(runner_settings):
            return as_answer(await _ask_selected_generation(workspace, question))
    if head_sha is None:
        raise ValueError("Cannot determine the current Git commit; run `rb-refresh` in a committed repository.")
    if versioned:
        pointer = select_ask_generation(
            workspace, head_sha, generation_config(base_settings)
        )
        if pointer is None:
            raise ValueError(
                f"No complete compatible knowledge for current commit {head_sha[:12]}. "
                "Run `rb-refresh` / 当前提交及祖先没有可用知识库，请先运行 rb-refresh。"
            )
        root = control_root(workspace) / "generations" / pointer["generation"]
        knowledge_head = str(pointer["head_sha"])
    else:
        root = control_root(workspace)
        artifacts = ("map.md", "agents", "conventions.md", "module_registry.json", "knowledge_graph.json")
        if not any((root / name).exists() for name in artifacts):
            with _settings_scope(runner_settings):
                return as_answer(await _ask_selected_generation(workspace, question))
        try:
            last_sha = (root / ".last_refresh_sha").read_text(encoding="utf-8").strip()
        except OSError:
            last_sha = ""
        if not is_ancestor(workspace, last_sha, head_sha):
            raise ValueError("Legacy knowledge is not on current history; run `rb-refresh` / 旧知识库不在当前分支历史上，请先刷新。")
        knowledge_head = last_sha
    context = collect_working_context(workspace, knowledge_head, head_sha)
    with _settings_scope(runner_settings), use_knowledge_root(root), use_working_context(context):
        answer = as_answer(await _ask_selected_generation(workspace, question))
    if workspace_head(workspace) != head_sha:
        raise ValueError("Git HEAD changed during the answer; ask again / 回答期间切换了代码版本，请重新提问。")
    latest = collect_working_context(workspace, knowledge_head, head_sha)
    changed = (latest.fingerprint or latest.prompt) != (context.fingerprint or context.prompt)
    return answer.with_notice(context.notice, suffix=WORKSPACE_CHANGE_SUFFIX if changed else "")


async def _ask_selected_generation(workspace: Path, question: str) -> AnswerResult:
    """Answer a question about the project against the selected knowledge root."""
    from repobrain_engine.config import get_settings
    from .host_runner import configured_host_runner

    api_concurrency()
    settings = get_settings()
    await _maybe_auto_refresh(workspace, settings)

    answer = await _ask_with_structured_facts(workspace, question)
    if answer is None:
        if configured_host_runner(settings.RB_HOST_RUNNER):
            answer = await _ask_with_host_runner(workspace, question, settings)
        else:
            answer = await run_with_provider_failover(
                lambda: _ask_pipeline_once(workspace, question),
                providers=get_provider_chain(settings),
                is_retryable=_is_retryable_ask_error,
                label="ask",
            )
    return as_answer(answer).with_notice("\n".join(_build_workspace_health_notices(workspace)))


def _should_auto_refresh(workspace: Path, settings) -> str | None:
    """Return a manual-refresh notice reason for ``rb-ask``.

    ``RB_ASK_AUTO_REFRESH`` is retained as a reminder toggle for backward
    compatibility.  Ask never mutates knowledge; refresh is explicitly manual.
    """
    mode = str(getattr(settings, "RB_ASK_AUTO_REFRESH", "stale")).strip().lower()
    if mode in {"off", "0", "false", "no", ""}:
        return None
    if current_working_context().prompt:
        return None  # The answer already explains source drift; editing need not stop.

    if not _structured_artifacts_available(workspace):
        return "no knowledge base found"

    lag = _get_refresh_commit_lag(workspace)
    if lag is not None and lag > 0:
        return f"knowledge base is {lag} commits behind HEAD"
    return None


async def _maybe_auto_refresh(workspace: Path, settings) -> None:
    """Emit a reminder without ever mutating knowledge during ask."""
    reason = _should_auto_refresh(workspace, settings)
    if reason is None:
        return
    print(
        f"[refresh-needed] {reason}; run `rb-refresh` manually. "
        "RB_ASK_AUTO_REFRESH is reminder-only and no longer runs refresh.",
        file=sys.stderr,
    )


async def _ask_pipeline_once(workspace: Path, question: str) -> AnswerResult:
    """Run one ask attempt: agent.md knowledge path when available, else reviewer swarm."""
    if _structured_artifacts_available(workspace):
        print("[1/4] Loading module knowledge...", file=sys.stderr)
        answer = await answer_from_documents(workspace, question, _run_with_optional_stream)
        if answer is not None:
            return answer
        print("[1/4] No module knowledge matched; running direct workspace review.", file=sys.stderr)

    return as_answer(await _ask_with_legacy_swarm(workspace, question))


async def _ask_with_host_runner(workspace: Path, question: str, settings) -> AnswerResult:
    """Run an explicit local host runner instead of the Agent SDK provider path."""
    from repobrain_engine.hub.host_runner import HostRunnerError, run_host_runner

    retrieval_mode = os.environ.get("RB_ASK_RETRIEVAL_FIRST", "1").strip().lower()
    retrieval_evidence: str | None = None
    if retrieval_mode in {"1", "true", "yes", "2"}:
        retrieval_evidence = _build_retrieval_semantic_answer(workspace, question)
        if retrieval_evidence and retrieval_mode == "2":
            print("[1/2] Retrieval-first answer hit; skipping host runner.", file=sys.stderr)
            return AnswerResult(retrieval_evidence)

    print("[1/2] Gathering project context for local host runner...", file=sys.stderr)
    selection = await host_knowledge(workspace, question, settings)
    if selection.failure:
        raise HostRunnerError(selection.failure)
    context_parts = [_build_ask_context(workspace, question), selection.text]
    context = "\n\n".join(part for part in context_parts if part.strip())
    graph_context = _build_graph_skill_context(workspace, question) if _is_structure_query(question) else None

    print(
        f"[2/2] Asking local host runner '{settings.RB_HOST_RUNNER}'...",
        file=sys.stderr,
    )
    result = await run_host_runner(
        structured=True,
        runner=settings.RB_HOST_RUNNER,
        workspace=workspace,
        question=question,
        context=context,
        retrieval_evidence=retrieval_evidence,
        graph_context=graph_context,
        model=settings.RB_HOST_MODEL,
        command=settings.RB_HOST_COMMAND,
        output_mode=settings.RB_HOST_OUTPUT_MODE,
        timeout_seconds=settings.RB_HOST_TIMEOUT_SECONDS,
        max_context_chars=settings.RB_HOST_MAX_CONTEXT_CHARS,
    )

    return as_answer(result).with_limitations(selection.limitations)


async def _build_host_runner_agent_context(workspace: Path, question: str, settings) -> str:
    """Preview the host routing context without invoking the answer model."""
    return (await host_knowledge(workspace, question, settings)).text


@asynccontextmanager
async def _review_tools(enabled: bool):
    """Close opted-in external tools even if initialization or agent setup fails."""
    authorized = os.environ.get("RB_ALLOW_MCP", "").strip().lower() in {"1", "true", "yes"}
    if not enabled or not authorized:
        yield None
        return
    from repobrain_engine.mcp_client import MCPClientManager

    manager = MCPClientManager()
    try:
        try:
            await manager.initialize()
            tools = manager.get_all_tools_as_callables()
        except Exception as exc:
            raise RuntimeError(f"MCP initialization failed: {redact_secrets(exc)}") from None
        yield tools
    finally:
        await manager.shutdown()


async def _ask_with_legacy_swarm(workspace: Path, question: str) -> str:
    """Run the direct workspace reviewer swarm ask workflow."""
    from repobrain_engine.config import get_settings
    from repobrain_engine.hub.agents import build_reviewer_agent, create_model

    settings = get_settings()
    model = create_model(settings)

    print("[1/3] Gathering project context...", file=sys.stderr)

    retrieval_mode = os.environ.get("RB_ASK_RETRIEVAL_FIRST", "1").strip().lower()
    retrieval_evidence: str | None = None
    if retrieval_mode in {"1", "true", "yes", "2"}:
        retrieval_evidence = _build_retrieval_semantic_answer(workspace, question)
        if retrieval_evidence and retrieval_mode == "2":
            print("[2/3] Retrieval-first answer hit; skipping LLM.", file=sys.stderr)
            return retrieval_evidence

    context = _build_ask_context(workspace, question)
    graph_skill_context = None
    if _is_structure_query(question):
        graph_skill_context = _build_graph_skill_context(workspace, question)

    prompt_parts = [f"Project context:\n{context}"]
    if retrieval_evidence:
        prompt_parts.append(f"Code evidence (from retrieval):\n{retrieval_evidence}")
    if graph_skill_context:
        prompt_parts.append(graph_skill_context)
    prompt_parts.append(f"Question: {question}")
    prompt = "\n\n".join(prompt_parts)

    print("[2/3] Analyzing with multi-agent swarm...", file=sys.stderr)
    async with _review_tools(settings.MCP_ENABLED) as mcp_tools:
        agent = build_reviewer_agent(model, workspace=workspace, mcp_tools=mcp_tools)
        result_text = await _run_with_optional_stream(
            agent=agent,
            prompt=prompt,
            max_turns=50,
            timeout=float(os.environ.get("RB_ASK_TIMEOUT_SECONDS", "240")),
            stream_enabled=settings.STREAM_ENABLED,
            progress_label="Analyzing with multi-agent swarm...",
        )

    print("[3/3] Synthesizing answer...", file=sys.stderr)
    return result_text


async def _ask_with_structured_facts(workspace: Path, question: str) -> AnswerResult | None:
    """Query the pinned generation once. A stale result must not reopen old Markdown."""
    from .task_context import answer_context

    payload = await asyncio.to_thread(answer_context, workspace, question)
    if not payload:
        return None  # Older generation without structured analysis
    return await answer_from_context(workspace, question, payload)


async def _ask_with_agent_md(workspace: Path, question: str) -> str | None:
    """Return the answer text for callers of the document-only path."""
    result = await answer_from_documents(workspace, question, _run_with_optional_stream)
    return result.answer if result is not None else None
