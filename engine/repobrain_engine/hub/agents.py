"""Create model-bound agents for refresh, routing and direct workspace review."""
from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from ._utils import redact_secrets
from .agent_prompts import (
    _SCAN_ANALYST_INSTRUCTIONS,
    _ARCHITECTURE_REVIEWER_INSTRUCTIONS,
    _CONVENTION_WRITER_INSTRUCTIONS,
    _SINGLE_TURN_CONVENTION_INSTRUCTIONS,
    _ROUTER_INSTRUCTIONS,
    _MODULE_AGENT_INSTRUCTIONS_TEMPLATE,
    _GIT_AGENT_INSTRUCTIONS,
    _MCP_TOOLS_ADDENDUM,
    _REFRESH_MODULE_INSTRUCTIONS_TEMPLATE,
    _REFRESH_GIT_INSTRUCTIONS,
    _REFRESH_PRELOADED_INSTRUCTIONS_TEMPLATE,
    _COMPACT_MODULE_TEMPLATE,
)

if TYPE_CHECKING:
    from repobrain_engine.config import Settings
    from agents.models.interface import Model
    from repobrain_engine.hub.host_runner import HostRunnerModel


# Sent when a custom endpoint is configured without a key.
_NO_API_KEY = "no-key-required"
_OPENAI_URL = "https://api.openai.com/v1"


def create_model(settings: "Settings") -> "Model | HostRunnerModel":
    """Bind credentials and endpoint to this operation, including on failover."""
    from repobrain_engine.hub._providers import current_provider_override

    override = current_provider_override()
    base_url = override.base_url if override else settings.OPENAI_BASE_URL
    model = override.model if override else settings.OPENAI_MODEL
    key = override.api_key if override else settings.OPENAI_API_KEY
    # OpenAI's Chat Completions rejects function tools on GPT-6 unless reasoning
    # is off, so GPT-6 on OpenAI itself goes through the Responses API.
    # RB_REASONING_EFFORT=none already works on Chat Completions, so leave it there.
    if (
        key
        and model.startswith("gpt-6")
        and (base_url or _OPENAI_URL).rstrip("/") == _OPENAI_URL
        and os.environ.get("RB_REASONING_EFFORT", "").strip() != "none"
    ):
        from agents import OpenAIResponsesModel
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=key, base_url=_OPENAI_URL)
        return OpenAIResponsesModel(model=model, openai_client=client)

    if override is not None or settings.OPENAI_BASE_URL:
        from agents.extensions.models.litellm_model import LitellmModel

        custom_base_url = override.base_url if override else settings.OPENAI_BASE_URL
        api_key = (override.api_key if override else settings.OPENAI_API_KEY) or None
        if api_key is None and custom_base_url:
            # The OpenAI client refuses to send a request without a key, so a
            # blank key ("Leave blank if not required") failed with "Missing
            # credentials" before reaching a keyless server such as Ollama or
            # vLLM. Such servers ignore the value; one that needs a key still
            # rejects the request.
            api_key = _NO_API_KEY

        return LitellmModel(
            model=f"openai/{override.model if override else settings.OPENAI_MODEL}",
            base_url=custom_base_url or "https://api.openai.com/v1",
            api_key=api_key,
        )

    if settings.OPENAI_API_KEY:
        from agents import OpenAIResponsesModel
        from openai import AsyncOpenAI

        client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY, base_url="https://api.openai.com/v1")
        return OpenAIResponsesModel(model=settings.OPENAI_MODEL, openai_client=client)

    # No API key configured — drive a local headless CLI if requested.
    from repobrain_engine.hub.host_runner import (
        HostRunnerModel,
        is_host_runner_enabled,
    )

    # Use getattr so callers passing a minimal settings stub (older tests,
    # embedders) without the RB_HOST_* fields still get the ValueError path.
    host_runner = getattr(settings, "RB_HOST_RUNNER", "")
    if is_host_runner_enabled(host_runner):
        return HostRunnerModel(
            runner=host_runner,
            workspace=settings.project_root_path,
            model=getattr(settings, "RB_HOST_MODEL", None),
            command=getattr(settings, "RB_HOST_COMMAND", None),
            output_mode=getattr(settings, "RB_HOST_OUTPUT_MODE", None),
            timeout_seconds=getattr(settings, "RB_HOST_TIMEOUT_SECONDS", None),
        )

    raise ValueError(
        "No LLM configured. Run rb-setup or set OPENAI_BASE_URL, "
        "OPENAI_API_KEY, and OPENAI_MODEL in .env — or set RB_HOST_RUNNER "
        "(codex/generic) to drive a local CLI without an API key."
    )


def _import_agent():
    """Import Agent class with a helpful error message."""
    try:
        from agents import Agent
        return Agent
    except ImportError:
        raise ImportError(
            "OpenAI Agent SDK not found. Install: pip install repobrain-engine"
        ) from None


def _get_model_settings_kwargs(model: object = None) -> dict:
    """Build Agent kwargs carrying model_settings from RB_REASONING_EFFORT.

    The Responses API takes ``reasoning.effort``. Chat Completions takes
    ``reasoning_effort``, sent through ``extra_body``.
    Returns empty dict if env var is not set (for SDK compatibility).
    """
    import os

    import agents
    from agents import ModelSettings

    effort = os.environ.get("RB_REASONING_EFFORT", "").strip()
    if not effort:
        return {}
    responses_model = getattr(agents, "OpenAIResponsesModel", None)
    if responses_model is not None and isinstance(model, responses_model):
        from openai.types.shared import Reasoning

        return {"model_settings": ModelSettings(reasoning=Reasoning(effort=effort))}
    return {"model_settings": ModelSettings(extra_body={"reasoning_effort": effort})}


def build_refresh_swarm(model: str):
    """Build the Refresh Swarm — a 3-agent chain for project analysis.

    Flow: ScanAnalyst → ArchitectureReviewer → ConventionWriter

    Args:
        model: Model identifier string.

    Returns:
        The entry-point Agent (ScanAnalyst). Pass it to Runner.run().
    """
    Agent = _import_agent()

    convention_writer = Agent(
        name="ConventionWriter",
        instructions=_CONVENTION_WRITER_INSTRUCTIONS,
        model=model,
        **_get_model_settings_kwargs(model),
    )

    architecture_reviewer = Agent(
        name="ArchitectureReviewer",
        instructions=_ARCHITECTURE_REVIEWER_INSTRUCTIONS,
        model=model,
        handoffs=[convention_writer],
        **_get_model_settings_kwargs(model),
    )

    scan_analyst = Agent(
        name="ScanAnalyst",
        instructions=_SCAN_ANALYST_INSTRUCTIONS,
        model=model,
        handoffs=[architecture_reviewer],
        **_get_model_settings_kwargs(model),
    )

    return scan_analyst


def build_single_turn_convention_agent(model):
    """Build a tool-free, single-turn conventions agent (no handoffs).

    This collapses the 3-hop ScanAnalyst → ArchitectureReviewer →
    ConventionWriter handoff chain into one agent so it can be driven by a
    :class:`~repobrain_engine.hub.host_runner.HostRunnerModel`, which only
    supports single-turn, tool-free, handoff-free generation.

    Args:
        model: Model identifier string or a ``Model`` instance.

    Returns:
        A single Agent that emits the conventions Markdown in one turn.
    """
    Agent = _import_agent()
    return Agent(
        name="ConventionWriterSingleTurn",
        instructions=_SINGLE_TURN_CONVENTION_INSTRUCTIONS,
        model=model,
        **_get_model_settings_kwargs(model),
    )


# -- Refresh Module Agents --------------------------------------------------


def _wrap_tools(tool_dict: dict) -> list:
    """Wrap plain functions with the Agent SDK ``function_tool`` decorator.

    Args:
        tool_dict: Mapping of tool name to callable (from create_ask_tools).

    Returns:
        List of decorated tool functions.
    """
    try:
        from agents import function_tool
    except ImportError:
        raise ImportError("OpenAI Agent SDK function_tool is required for source inspection.") from None
    return [function_tool(fn) for fn in tool_dict.values()]


def _detect_areas(workspace: Path) -> list[str]:
    """Detect code areas in a project (with two-level resolution).

    Args:
        workspace: Project root directory.

    Returns:
        List of module identifiers (e.g. ``["engine_hub", "engine_tools", "cli"]``).
    """
    from repobrain_engine.hub.scanner import detect_modules
    return detect_modules(workspace)


def _resolve_module_path(workspace: Path, module_id: str) -> Path:
    """Resolve a module identifier to its filesystem directory.

    Args:
        workspace: Project root directory.
        module_id: Module identifier from :func:`_detect_areas`.

    Returns:
        Absolute path to the module directory.
    """
    from repobrain_engine.hub.scanner import resolve_module_path
    return resolve_module_path(workspace, module_id)


def build_refresh_module_swarm(
    model: str,
    workspace: Path,
) -> list:
    """Build RefreshModuleAgents that self-learn their code areas.

    Each agent is given its module's code structure, exploration tools,
    and a write tool to persist its knowledge document.

    Args:
        model: Model identifier string.
        workspace: Project root directory.

    Returns:
        List of (module_name, Agent) tuples. Run each agent with
        Runner.run() to trigger self-learning.
    """
    Agent = _import_agent()

    from repobrain_engine.hub.scanner import detect_modules, generate_module_context, resolve_module_path
    from repobrain_engine.hub.ask_tools import (
        create_ask_tools,
        create_write_tools,
    )

    modules = detect_modules(workspace)
    agents_list: list = []

    for mod in modules:
        mod_path = resolve_module_path(workspace, mod)
        # Get code structure for this module
        structure = generate_module_context(workspace, mod_path.name)

        # Create tools: code exploration (scoped to module) + write doc
        explore_tools = create_ask_tools(mod_path)
        write_tools = create_write_tools(workspace, mod)
        all_tools = {**explore_tools, **write_tools}

        instructions = _REFRESH_MODULE_INSTRUCTIONS_TEMPLATE.format(
            module=mod,
            structure=structure,
        )

        agent = Agent(
            name=f"RefreshModule_{mod}",
            instructions=instructions,
            model=model,
            tools=_wrap_tools(all_tools),
            **_get_model_settings_kwargs(model),
        )
        agents_list.append((mod, agent))

    return agents_list


def build_refresh_module_swarm_v2(
    model: str,
    workspace: Path,
    modules_filter: list[str] | None = None,
) -> list:
    """Build RefreshModuleAgents using smart functional grouping.

    Uses knowledge-graph import relationships to group files into
    functional units. Pre-loads file contents into agent context
    instead of using tool calls.

    Each group has one extraction pass. Behavioral rules receive a separate review.
    Each group has one document. The routing inventory is derived at publication.

    Args:
        model: Model identifier string.
        workspace: Project root directory.
        modules_filter: Optional list of module names to process.
            When provided, only these modules are included.

    Returns:
        List of ``(module_name, group_entries)`` tuples where each
        ``group_entries`` item is ``(group_name, FileGroup, Agent)``.
    """
    Agent = _import_agent()

    from repobrain_engine.hub.scanner import detect_modules, resolve_module_path
    from repobrain_engine.hub.module_grouping import (
        load_module_files,
        group_files,
        format_group_context,
    )

    from repobrain_engine.config import get_settings

    from .fact_extraction import fact_prompt
    from .group_facts import facts_enabled

    settings = get_settings()
    analyze_facts = facts_enabled(settings)
    target = settings.RB_MODULE_DOC_TARGET_CHARS
    template = _COMPACT_MODULE_TEMPLATE if target else _REFRESH_PRELOADED_INSTRUCTIONS_TEMPLATE
    modules = detect_modules(workspace)
    if modules_filter is not None:
        modules = [m for m in modules if m in modules_filter]
    result: list = []

    for mod in modules:
        mod_path = resolve_module_path(workspace, mod)
        files = load_module_files(mod_path, workspace)

        if not files:
            continue

        groups = group_files(files, workspace)

        if not groups:
            continue

        group_entries: list[tuple[str, object, object]] = []
        for i, group in enumerate(groups):
            if analyze_facts:
                instructions = fact_prompt(workspace, group, target)
            else:
                instructions = template.format(
                    target_chars=target,
                    module=mod,
                    group_name=group.name,
                    file_count=len(group.files),
                    token_count=group.total_tokens,
                    file_context=redact_secrets(format_group_context(group)),
                )
            agent = Agent(
                name=f"RefreshModule_{mod}_sub{i}_{group.name}",
                instructions=instructions,
                model=model,
                **_get_model_settings_kwargs(model),
            )
            group_entries.append((group.name, group, agent))

        result.append((mod, group_entries))

    return result


def build_refresh_git_agent(model: str, workspace: Path):
    """Build the RefreshGitAgent that analyzes git history.

    Args:
        model: Model identifier string.
        workspace: Project root directory.

    Returns:
        The GitAgent. Run with Runner.run() to trigger self-learning.
    """
    Agent = _import_agent()

    from repobrain_engine.hub.scanner import extract_git_insights
    from repobrain_engine.hub.ask_tools import (
        create_git_tools,
        create_git_write_tools,
    )

    git_data = redact_secrets(extract_git_insights(workspace))
    git_tools = create_git_tools(workspace)
    write_tools = create_git_write_tools(workspace)
    all_tools = {**git_tools, **write_tools}

    instructions = _REFRESH_GIT_INSTRUCTIONS.format(git_data=git_data)

    return Agent(
        name="RefreshGitAgent",
        instructions=instructions,
        model=model,
        tools=_wrap_tools(all_tools),
        **_get_model_settings_kwargs(model),
    )


def _router_instructions(
    names: list[str], inventory, structure: str, skills: str, capability: str,
) -> str:
    """Use one routing source in preference order and preserve the actual worker names."""
    if inventory.routing_map:
        title, text = "Module Map", inventory.routing_map
    elif registry := inventory.note("module_registry.md"):
        title, text = "Module Registry", registry
    else:
        title, text = "Project Structure Map", structure
    prompt = (
        f"{_ROUTER_INSTRUCTIONS}\n\n**Available agents:** {', '.join(names)}\n\n"
        f"**{title}:**\n{text}{capability}"
    )
    return prompt + (f"\n\n**Loaded Skills:**\n{skills}" if skills.strip() else "")


def build_ask_swarm(
    model: str,
    workspace: Optional[Path] = None,
    mcp_tools: Optional[dict] = None,
):
    """Build the Ask Swarm using a dynamic module-based Router-Worker pattern.

    Each detected module gets a ModuleAgent pre-loaded with its knowledge
    document (generated during refresh). A GitAgent handles git-related
    questions. All agents can handoff to each other for cross-module
    communication.

    Args:
        model: Model identifier string.
        workspace: Project root directory.  When ``None`` the swarm
            falls back to a single agent without tools.
        mcp_tools: Optional dict of MCP tool callables that should be
            injected into every worker agent.

    Returns:
        The entry-point Agent (Router). Pass it to Runner.run().
    """
    Agent = _import_agent()

    if workspace is None:
        return Agent(
            name="AskAgent",
            instructions=(
                "Answer the user's question about the project based on "
                "the provided context.  Be concise and cite file paths."
            ),
            model=model,
            **_get_model_settings_kwargs(model),
        )

    from repobrain_engine.hub.ask_tools import (
        create_ask_tools,
        create_git_tools,
    )
    from repobrain_engine.skills.loader import load_skills
    from .ask_documents import DocumentInventory

    inventory = DocumentInventory.collect(workspace)
    shared_skill_tools: dict = {}
    skill_docs = load_skills(shared_skill_tools) or ""
    wrapped_mcp: list = []
    mcp_tools_section = ""
    mcp_capability_note = ""
    if mcp_tools:
        wrapped_mcp = _wrap_tools(mcp_tools)
        tool_names = list(mcp_tools.keys())
        mcp_tool_list = "\n".join(f"- ``{name}``" for name in tool_names)
        mcp_tools_section = _MCP_TOOLS_ADDENDUM.format(
            mcp_tool_list=mcp_tool_list,
        )
        mcp_capability_note = (
            f"\n\n**MCP tools available** (all agents): {', '.join(tool_names)}"
        )

    # Detect modules and build ModuleAgents
    areas = _detect_areas(workspace)
    workers: list = []

    for mod in areas:
        knowledge = inventory.module_knowledge(mod)
        mod_path = _resolve_module_path(workspace, mod)
        mod_tools = create_ask_tools(mod_path)
        # Reuse globally loaded skill tools to avoid repeated scanning overhead.
        mod_tools.update(shared_skill_tools)
        wrapped = _wrap_tools(mod_tools)

        agent = Agent(
            name=f"Module_{mod}",
            instructions=_MODULE_AGENT_INSTRUCTIONS_TEMPLATE.format(
                module=mod,
                knowledge=knowledge,
                mcp_tools_section=mcp_tools_section,
            ),
            model=model,
            tools=wrapped + wrapped_mcp,
            **_get_model_settings_kwargs(model),
        )
        workers.append(agent)

    # Build GitAgent
    git_knowledge = inventory.note("modules/_git_insights.md") or "(No saved Git insights. Inspect history.)"
    git_tools = create_git_tools(workspace)
    ask_tools = create_ask_tools(workspace)
    ask_tools.update(shared_skill_tools)
    git_all_tools = {**git_tools}
    # Add git_file_history from ask_tools if available
    if "git_file_history" in ask_tools:
        git_all_tools["git_file_history"] = ask_tools["git_file_history"]

    git_agent = Agent(
        name="GitAgent",
        instructions=_GIT_AGENT_INSTRUCTIONS.format(knowledge=git_knowledge),
        model=model,
        tools=_wrap_tools(git_all_tools) + wrapped_mcp,
        **_get_model_settings_kwargs(model),
    )
    workers.append(git_agent)

    # Build full-project fallback worker
    structure = inventory.note("structure.md") or "(No saved map. Inspect current source.)"
    full_worker = Agent(
        name="Module_full_project",
        instructions=_MODULE_AGENT_INSTRUCTIONS_TEMPLATE.format(
            module="entire project",
            knowledge=structure,
            mcp_tools_section=mcp_tools_section,
        ),
        model=model,
        tools=_wrap_tools(ask_tools) + wrapped_mcp,
        **_get_model_settings_kwargs(model),
    )
    workers.append(full_worker)

    router_instructions = _router_instructions(
        [worker.name for worker in workers], inventory, structure, skill_docs, mcp_capability_note,
    )
    router = Agent(
        name="Router",
        instructions=router_instructions,
        model=model,
        handoffs=workers,
        **_get_model_settings_kwargs(model),
    )

    # Star topology: workers hand off back to Router only.
    # This avoids O(N²) handoff references and keeps the Router as
    # the single routing authority for cross-module questions.
    for worker in workers:
        worker.handoffs = [router]

    return router


def build_refresh_agent(model: str):
    """Build the refresh swarm entry-point agent.

    Args:
        model: Model identifier string.

    Returns:
        The entry-point Agent for the Refresh Swarm.
    """
    return build_refresh_swarm(model)


def build_reviewer_agent(
    model: str,
    workspace: Optional[Path] = None,
    mcp_tools: Optional[dict] = None,
):
    """Build the ask swarm entry-point agent.

    Args:
        model: Model identifier string.
        workspace: Project root directory (passed to build_ask_swarm).
        mcp_tools: Optional dict of MCP tool callables.

    Returns:
        The entry-point Agent for the Ask Swarm.
    """
    return build_ask_swarm(model, workspace=workspace, mcp_tools=mcp_tools)
