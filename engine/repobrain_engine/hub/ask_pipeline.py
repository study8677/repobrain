"""Ask pipeline — answer questions about the project.

Orchestrates version selection, host-runner / provider execution, and
agent-doc routing. Context builders live in :mod:`ask_context` and code
retrieval helpers live in :mod:`ask_retrieval`.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path

from repobrain_engine._answer_format import WORKSPACE_CHANGE_SUFFIX
from repobrain_engine.hub.ask_context import (  # noqa: F401
    _build_ask_context,
    _build_graph_skill_context,
    _build_living_knowledge_section,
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
    _query_living_knowledge_for_ask,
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
    WorkingContext,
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


def _pin_ask_generation(lease: ExitStack, workspace: Path, head_sha: str, config: dict) -> str:
    """Retry a lost selection once, before executing any answer work."""
    from .refresh_lifecycle import load_baseline
    from .storage import use_knowledge_root
    from .versions import select_ask_generation

    for attempt in range(2):
        pointer = select_ask_generation(workspace, head_sha, config)
        if pointer is None:
            raise ValueError(
                f"No complete compatible knowledge for current commit {head_sha[:12]}. "
                "Run `rb-refresh` / 当前提交及祖先没有可用知识库，请先运行 rb-refresh。"
            )
        root = control_root(workspace) / "generations" / pointer["generation"]
        try:
            lease.enter_context(use_knowledge_root(root))
        except FileNotFoundError:
            if attempt or root.is_dir():
                raise
            continue
        checked, _ = load_baseline(workspace, config, pointer=pointer, check_fingerprint=False)
        if checked is None:
            raise ValueError("Selected knowledge changed before it could be pinned. Run rb-refresh.")
        return str(pointer["head_sha"])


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
    with ExitStack() as lease:
        if versioned:
            knowledge_head = _pin_ask_generation(lease, workspace, head_sha, generation_config(base_settings))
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
            lease.enter_context(use_knowledge_root(root))
            knowledge_head = last_sha
        context = collect_working_context(workspace, knowledge_head, head_sha)
        with _settings_scope(runner_settings), use_working_context(context):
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


_HOST_AGENT_HEADER_RE = re.compile(r"(?m)^## \.repobrain/agents/([^\n]+)$")


def _extract_host_selected_paths(selection_text: str) -> list[str]:
    paths: list[str] = []
    for raw in _HOST_AGENT_HEADER_RE.findall(selection_text or ""):
        label = raw.strip().removesuffix(".md")
        if label and label not in paths:
            paths.append(label)
    return paths


async def _ask_with_host_runner(workspace: Path, question: str, settings) -> AnswerResult:
    """Run an explicit local host runner instead of the Agent SDK provider path."""
    from repobrain_engine.hub.host_runner import HostRunnerError, run_host_runner

    retrieval_mode = os.environ.get("RB_ASK_RETRIEVAL_FIRST", "1").strip().lower()
    retrieval_evidence: str | None = None
    if retrieval_mode in {"1", "true", "yes", "2"}:
        retrieval_evidence = _build_retrieval_semantic_answer(workspace, question)
        if retrieval_evidence and retrieval_mode == "2":
            living_result, living_md = _query_living_knowledge_for_ask(workspace, question)
            print("[1/2] Retrieval-first answer hit; skipping host runner.", file=sys.stderr)
            body = f"{living_md}\n\n{retrieval_evidence}" if living_md else retrieval_evidence
            return AnswerResult(body, limitations=list(living_result["warnings"]))

    print("[1/2] Gathering project context for local host runner...", file=sys.stderr)
    selection = await host_knowledge(workspace, question, settings)
    if selection.failure:
        raise HostRunnerError(selection.failure)
    selected_paths = _extract_host_selected_paths(selection.text)
    living_result, _ = _query_living_knowledge_for_ask(
        workspace,
        question,
        paths=selected_paths or None,
    )
    ask_ctx = (
        _build_ask_context(workspace, question, paths=selected_paths)
        if selected_paths
        else _build_ask_context(workspace, question)
    )
    context_parts = [ask_ctx, selection.text]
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

    limitations = [*living_result["warnings"], *selection.limitations]
    return as_answer(result).with_limitations(limitations)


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
            living_md = _build_living_knowledge_section(workspace, question)
            print("[2/3] Retrieval-first answer hit; skipping LLM.", file=sys.stderr)
            return f"{living_md}\n\n{retrieval_evidence}" if living_md else retrieval_evidence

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


def _inject_living_knowledge_into_packet(
    packet: dict,
    living_result: dict,
) -> dict:
    """Place top-priority living knowledge right after ``schema`` when absent."""
    if "living_knowledge" in packet:
        return packet
    lk_block = {
        "priority": "highest",
        "guardrails": living_result["guardrails"],
        "pitfalls": living_result["pitfalls"],
        "decisions": living_result["decisions"],
        "rules": [living_result["rules"]] if living_result["rules"] is not None else [],
        "warnings": living_result["warnings"],
    }
    ordered: dict = {}
    if "schema" in packet:
        ordered["schema"] = packet["schema"]
    ordered["living_knowledge"] = lk_block
    for key, value in packet.items():
        if key not in ("schema", "living_knowledge"):
            ordered[key] = value
    return ordered


async def _ask_with_structured_facts(workspace: Path, question: str) -> AnswerResult | None:
    """Query the pinned generation once. A stale result must not reopen old Markdown."""
    from .task_context import answer_context

    payload = await asyncio.to_thread(answer_context, workspace, question)
    if not payload:
        return None  # Older generation without structured analysis

    try:
        packet = json.loads(payload)
    except json.JSONDecodeError:
        return await answer_from_context(workspace, question, payload)
    if not isinstance(packet, dict):
        return await answer_from_context(workspace, question, payload)

    ev_paths: list[str] = []
    ev_symbols: list[str] = []
    evidence = packet.get("evidence")
    if isinstance(evidence, list):
        for row in evidence:
            if not isinstance(row, dict):
                continue
            path = row.get("path")
            if isinstance(path, str) and path.strip() and path.strip() not in ev_paths:
                ev_paths.append(path.strip())
            symbol = row.get("symbol")
            if isinstance(symbol, str) and symbol.strip() and symbol.strip() not in ev_symbols:
                ev_symbols.append(symbol.strip())

    living_result, living_md = _query_living_knowledge_for_ask(
        workspace,
        question,
        paths=ev_paths or None,
        symbols=ev_symbols or None,
        max_chars=8_000,
    )
    if not living_md:
        return await answer_from_context(workspace, question, payload)

    if isinstance(evidence, list) and not evidence:
        raw_gaps = packet.get("limitations", [])
        if isinstance(raw_gaps, list) and all(isinstance(g, str) for g in raw_gaps):
            merged_gaps = list(dict.fromkeys([*living_result["warnings"], *raw_gaps]))
            return AnswerResult(
                f"{living_md}\n\nNo current source evidence matched this question.",
                limitations=merged_gaps,
            )

    enriched = _inject_living_knowledge_into_packet(packet, living_result)
    enriched_payload = (
        payload
        if enriched is packet
        else json.dumps(enriched, ensure_ascii=False, separators=(",", ":"))
    )

    cur = current_working_context()
    prompt_with_living = "\n\n".join(filter(None, (living_md, cur.prompt)))
    with use_working_context(
        WorkingContext(
            prompt=prompt_with_living,
            notice=cur.notice,
            fingerprint=cur.fingerprint,
        )
    ):
        result = await answer_from_context(workspace, question, enriched_payload)

    if living_result["warnings"]:
        result = result.with_limitations(living_result["warnings"])
    return result


async def _ask_with_agent_md(workspace: Path, question: str) -> str | None:
    """Return the answer text for callers of the document-only path."""
    result = await answer_from_documents(workspace, question, _run_with_optional_stream)
    return result.answer if result is not None else None
