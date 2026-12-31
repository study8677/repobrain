"""Create model-bound agents for refresh, routing and direct workspace review."""
from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from repobrain_engine.config import OPENAI_URL, get_settings, is_openai_endpoint

from ._utils import redact_secrets
from .agent_prompts import (
    _ARCHITECTURE_REVIEWER_INSTRUCTIONS,
    _COMPACT_MODULE_TEMPLATE,
    _CONVENTION_WRITER_INSTRUCTIONS,
    _GIT_AGENT_INSTRUCTIONS,
    _MCP_TOOLS_ADDENDUM,
    _MODULE_AGENT_INSTRUCTIONS_TEMPLATE,
    _REFRESH_GIT_INSTRUCTIONS,
    _REFRESH_MODULE_INSTRUCTIONS_TEMPLATE,
    _REFRESH_PRELOADED_INSTRUCTIONS_TEMPLATE,
    _ROUTER_INSTRUCTIONS,
    _SCAN_ANALYST_INSTRUCTIONS,
    _SINGLE_TURN_CONVENTION_INSTRUCTIONS,
)

if TYPE_CHECKING:
    from agents.models.interface import Model

    from repobrain_engine.config import Settings
    from repobrain_engine.hub.host_runner import HostRunnerModel
    from repobrain_engine.mcp_client import MCPTool


# Sent when a custom endpoint is configured without a key.
_NO_API_KEY = "no-key-required"


# Tool and reasoning capabilities vary even within a GPT-6 release.
# https://developers.openai.com/api/docs/guides/latest-model/gpt-6-astra
# https://developers.openai.com/api/docs/guides/deployment-checklist
_CHAT_TOOLS_WITHOUT_REASONING = {"gpt-6-luna", "gpt-6-sol"}
_REASONING_REQUIRED = {
    "gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra",
}
_GPT6_MODELS = _CHAT_TOOLS_WITHOUT_REASONING | _REASONING_REQUIRED | {"gpt-6.1-terra"}


def _use_responses(model: str, base_url: str, effort: str) -> bool:
    """Choose a tool-capable route for the effective provider."""
    if not is_openai_endpoint(base_url):
        return False
    if model in _GPT6_MODELS:
        if effort == "minimal" or (effort == "none" and model in _REASONING_REQUIRED):
            raise ValueError(
                f"{model} does not support RB_REASONING_EFFORT={effort}. Use low or leave it unset."
            )
        # Key-only OpenAI has always used Responses, even with reasoning off.
        return not (base_url and effort == "none" and model in _CHAT_TOOLS_WITHOUT_REASONING)
    return not base_url


def create_model(settings: Settings) -> Model | HostRunnerModel:
    """Bind the endpoint, credentials and request options together, including on failover."""
    from repobrain_engine.hub._providers import current_provider_override

    override = current_provider_override()
    base_url = override.base_url if override else settings.OPENAI_BASE_URL
    name = override.model if override else settings.OPENAI_MODEL
    key = override.api_key if override else settings.OPENAI_API_KEY
    effort = getattr(settings, "RB_REASONING_EFFORT", "")

    if is_openai_endpoint(base_url) and key:
        name = name.removeprefix("openai/")
        if "/" in name:
            raise ValueError("Set OPENAI_BASE_URL to the provider's endpoint for a provider-qualified model.")

    if key and _use_responses(name, base_url, effort):
        from agents import OpenAIResponsesModel
        from openai import AsyncOpenAI
        from openai.types.shared import Reasoning

        client = AsyncOpenAI(api_key=key, base_url=OPENAI_URL)
        model = OpenAIResponsesModel(model=name, openai_client=client)
        model.rb_model_settings = {
            "store": False,
            "reasoning": Reasoning(effort=effort) if effort else None,
        }
        return model

    if override is not None or base_url:
        from agents.extensions.models.litellm_model import LitellmModel

        # Keyless compatible servers ignore the placeholder required by the SDK.
        model = LitellmModel(
            model=f"openai/{name}",
            base_url=base_url or OPENAI_URL,
            api_key=key or (_NO_API_KEY if base_url else None),
        )
        if is_openai_endpoint(base_url):
            # LiteLLM passes store through extra_args, including on automatic redirects.
            extra_args = {"store": False}
        else:
            # LiteLLM otherwise rewrites tool requests with active reasoning to
            # /responses based on the model name, even on third-party gateways.
            extra_args = {"_skip_responses_api_bridge": True}
            if effort:
                extra_args["allowed_openai_params"] = ["reasoning_effort"]
        model.rb_model_settings = {
            "extra_args": extra_args,
            "extra_body": {"reasoning_effort": effort} if effort else None,
        }
        return model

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


def create_agent(*, model, **kwargs):
    """Give each agent its own SDK settings from the model bound to this request."""
    try:
        from agents import Agent, ModelSettings
    except ImportError:
        raise ImportError(
            "OpenAI Agent SDK not found. Install: pip install repobrain-engine"
        ) from None

    options = getattr(model, "rb_model_settings", None)
    if options is not None:
        kwargs["model_settings"] = ModelSettings(**options)
    elif isinstance(model, str) and (effort := get_settings().RB_REASONING_EFFORT):
        kwargs["model_settings"] = ModelSettings(extra_body={"reasoning_effort": effort})
    return Agent(model=model, **kwargs)


def build_refresh_swarm(model: str):
    """Build the Refresh Swarm — a 3-agent chain for project analysis.

    Flow: ScanAnalyst → ArchitectureReviewer → ConventionWriter

    Args:
        model: Model identifier string.

    Returns:
        The entry-point Agent (ScanAnalyst). Pass it to Runner.run().
    """
    convention_writer = create_agent(
        name="ConventionWriter",
        instructions=_CONVENTION_WRITER_INSTRUCTIONS,
        model=model,
    )

    architecture_reviewer = create_agent(
        name="ArchitectureReviewer",
        instructions=_ARCHITECTURE_REVIEWER_INSTRUCTIONS,
        model=model,
        handoffs=[convention_writer],
    )

    scan_analyst = create_agent(
        name="ScanAnalyst",
        instructions=_SCAN_ANALYST_INSTRUCTIONS,
        model=model,
        handoffs=[architecture_reviewer],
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
    return create_agent(
        name="ConventionWriterSingleTurn",
        instructions=_SINGLE_TURN_CONVENTION_INSTRUCTIONS,
        model=model,
    )


# -- Refresh Module Agents --------------------------------------------------


def _mcp_function_tool(fn, tool: MCPTool):
    """Expose the server's named inputs instead of inferring a **kwargs parameter."""
    from agents import FunctionTool

    async def invoke(_context, raw: str):
        arguments = json.loads(raw)
        if not isinstance(arguments, dict):
            raise TypeError(f"{fn.__name__} expects a JSON object.")
        return await fn(**arguments)

    return FunctionTool(
        name=fn.__name__,
        description=tool.description,
        params_json_schema=tool.input_schema,
        strict_json_schema=False,
        on_invoke_tool=invoke,
    )


def _wrap_tools(tool_dict: dict) -> list:
    """Use discovered MCP schemas and infer schemas for plain Python functions.

    Args:
        tool_dict: Mapping of tool name to callable (from create_ask_tools).

    Returns:
        List of decorated tool functions.
    """
    try:
        from agents import function_tool
    except ImportError:
        raise ImportError("OpenAI Agent SDK function_tool is required for source inspection.") from None
    wrapped = []
    for fn in tool_dict.values():
        tool = getattr(fn, "mcp_tool", None)
        wrapped.append(_mcp_function_tool(fn, tool) if tool is not None else function_tool(fn))
    return wrapped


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
    from repobrain_engine.hub.ask_tools import (
        create_ask_tools,
        create_write_tools,
    )
    from repobrain_engine.hub.scanner import (
        detect_modules,
        generate_module_context,
        resolve_module_path,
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

        agent = create_agent(
            name=f"RefreshModule_{mod}",
            instructions=instructions,
            model=model,
            tools=_wrap_tools(all_tools),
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
    from repobrain_engine.hub.module_grouping import (
        format_group_context,
        group_files,
        load_module_files,
    )
    from repobrain_engine.hub.scanner import detect_modules, resolve_module_path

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
            agent = create_agent(
                name=f"RefreshModule_{mod}_sub{i}_{group.name}",
                instructions=instructions,
                model=model,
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
    from repobrain_engine.hub.ask_tools import (
        create_git_tools,
        create_git_write_tools,
    )
    from repobrain_engine.hub.scanner import extract_git_insights

    git_data = redact_secrets(extract_git_insights(workspace))
    git_tools = create_git_tools(workspace)
    write_tools = create_git_write_tools(workspace)
    all_tools = {**git_tools, **write_tools}

    instructions = _REFRESH_GIT_INSTRUCTIONS.format(git_data=git_data)

    return create_agent(
        name="RefreshGitAgent",
        instructions=instructions,
        model=model,
        tools=_wrap_tools(all_tools),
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
    workspace: Path | None = None,
    mcp_tools: dict | None = None,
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
    if workspace is None:
        return create_agent(
            name="AskAgent",
            instructions=(
                "Answer the user's question about the project based on "
                "the provided context.  Be concise and cite file paths."
            ),
            model=model,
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

        agent = create_agent(
            name=f"Module_{mod}",
            instructions=_MODULE_AGENT_INSTRUCTIONS_TEMPLATE.format(
                module=mod,
                knowledge=knowledge,
                mcp_tools_section=mcp_tools_section,
            ),
            model=model,
            tools=wrapped + wrapped_mcp,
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

    git_agent = create_agent(
        name="GitAgent",
        instructions=_GIT_AGENT_INSTRUCTIONS.format(knowledge=git_knowledge),
        model=model,
        tools=_wrap_tools(git_all_tools) + wrapped_mcp,
    )
    workers.append(git_agent)

    # Build full-project fallback worker
    structure = inventory.note("structure.md") or "(No saved map. Inspect current source.)"
    full_worker = create_agent(
        name="Module_full_project",
        instructions=_MODULE_AGENT_INSTRUCTIONS_TEMPLATE.format(
            module="entire project",
            knowledge=structure,
            mcp_tools_section=mcp_tools_section,
        ),
        model=model,
        tools=_wrap_tools(ask_tools) + wrapped_mcp,
    )
    workers.append(full_worker)

    router_instructions = _router_instructions(
        [worker.name for worker in workers], inventory, structure, skill_docs, mcp_capability_note,
    )
    router = create_agent(
        name="Router",
        instructions=router_instructions,
        model=model,
        handoffs=workers,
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
    workspace: Path | None = None,
    mcp_tools: dict | None = None,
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
