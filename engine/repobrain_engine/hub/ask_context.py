"""Context building, routing parsing, and health notices for the ask pipeline."""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from repobrain_engine.hub._utils import redact_secrets
from repobrain_engine.hub.storage import control_root, knowledge_root, read_current_pointer
from repobrain_engine.hub.working_context import current_working_context

logger = logging.getLogger(__name__)


def _iter_agent_docs(agents_dir: Path) -> list[tuple[str, Path]]:
    """Enumerate the same in-scope document labels for all answer backends."""
    if agents_dir.is_symlink():
        raise ValueError("Refusing linked knowledge inventory.")
    if not agents_dir.is_dir():
        return []
    docs: list[tuple[str, Path]] = []
    for item in sorted(agents_dir.iterdir(), key=lambda path: path.name):
        if item.name.startswith("."):
            continue
        if item.is_symlink():
            raise ValueError("Refusing linked knowledge document.")
        if item.is_file() and item.suffix == ".md":
            docs.append((item.name, item))
        elif item.is_dir():
            for md_file in sorted(item.glob("*.md")):
                if md_file.is_symlink():
                    raise ValueError("Refusing linked knowledge document.")
                if md_file.name.startswith(".") or not md_file.is_file():
                    continue
                docs.append((f"{item.name}/{md_file.name}", md_file))
    return docs


_HOST_MAP_LIMIT = 20_000


def _host_routing_map(root: Path, documents: dict[str, Path]) -> str:
    """Give each group summary space when the published map exceeds the host budget."""
    path = root / "map.md"
    if path.is_symlink():
        raise ValueError("Refusing linked module map.")
    if not path.is_file():
        return ""
    try:
        with path.open(encoding="utf-8") as stream:
            text = stream.read(_HOST_MAP_LIMIT + 1)
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"Cannot read module map ({type(exc).__name__}).") from exc
    if len(text) <= _HOST_MAP_LIMIT:
        return text

    # Published generations pair the full Markdown file list with structured
    # entries. Only match against the existing inventory. Never open paths
    # supplied by the index or extend the set of model-selectable labels.
    index = root / "map_entries.json"
    if not index.is_symlink() and index.is_file() and documents:
        try:
            entries = json.loads(index.read_text(encoding="utf-8"))
            if not isinstance(entries, list) or len(entries) != len(documents):
                raise ValueError("incomplete index")
            summaries = {}
            for entry in entries:
                artifact = entry["artifact_path"]
                summary = entry["summary"]
                if not isinstance(artifact, str) or not isinstance(summary, str):
                    raise ValueError("invalid index row")
                label = artifact.removeprefix("agents/")
                if not artifact.startswith("agents/") or label not in documents or label in summaries:
                    raise ValueError("unexpected document label")
                summaries[label] = " ".join(summary.split())
            prefixes = [f"- `{label}` " for label in documents]
            available = _HOST_MAP_LIMIT - sum(len(prefix) + 1 for prefix in prefixes)
            share = available // len(documents)
            if share >= 1:
                rows = []
                for label, prefix in zip(documents, prefixes):
                    summary = summaries[label]
                    if len(summary) > share:
                        summary = summary[:share - 1] + "…"
                    rows.append(prefix + summary)
                return "\n".join(rows)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            logger.warning("ask: could not use routing index (%s)", type(exc).__name__)

    # Older installations and hand-authored maps may lack structured entries.
    note = "\n[RepoBrain: partial map. Consult the document inventory for other groups.]"
    return text[:_HOST_MAP_LIMIT - len(note)] + note


def _structured_artifacts_available(workspace: Path) -> bool:
    """Return whether the module map and at least one agent document exist."""
    rb_dir = knowledge_root(workspace)
    if not (rb_dir / "map.md").is_file():
        return False
    try:
        return bool(_iter_agent_docs(rb_dir / "agents"))
    except ValueError:
        # A linked document is refused with its own message when the inventory is read.
        return True


def _prepend_workspace_health_notices(workspace: Path, answer: str) -> str:
    """Add non-blocking workspace health notices before an ask answer."""
    notices = _build_workspace_health_notices(workspace)
    if not notices:
        return answer
    return "\n".join(notices + [answer])


def _build_workspace_health_notices(workspace: Path) -> list[str]:
    """Return staleness/degradation notices for existing knowledge artifacts."""
    notices: list[str] = []
    behind_count = _get_refresh_commit_lag(workspace)
    if behind_count and behind_count > 0 and not current_working_context().notice:
        notices.append(
            "⚠ Knowledge base is "
            f"{behind_count} commit(s) behind HEAD -- consider running "
            "rb-refresh."
        )

    degraded_modules = _load_degraded_status_modules(workspace)
    if degraded_modules:
        notices.append(
            "⚠ Knowledge base has partial/failed module knowledge for: "
            f"{', '.join(degraded_modules)}."
        )
    return notices


def _get_refresh_commit_lag(workspace: Path) -> int | None:
    """Return commits between last refresh SHA and HEAD, or None on failure."""
    # An ask may pin a historical generation while current.json still refers
    # to the last refresh on another branch. Use the selected snapshot first.
    from repobrain_engine.hub.refresh_lifecycle import read_json_object

    snapshot = read_json_object(knowledge_root(workspace) / "snapshot.json")
    if snapshot and snapshot.get("head_sha"):
        return _count_commit_lag(workspace, str(snapshot["head_sha"]))
    pointer = read_current_pointer(workspace)
    if pointer is not None:
        last_sha = str(pointer.get("head_sha", "")).strip()
        if not last_sha:
            return None
        return _count_commit_lag(workspace, last_sha)

    sha_path = workspace / ".repobrain" / ".last_refresh_sha"
    try:
        last_sha = sha_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not last_sha:
        return None

    return _count_commit_lag(workspace, last_sha)


def _count_commit_lag(workspace: Path, last_sha: str) -> int | None:
    """Count commits between ``last_sha`` and HEAD."""
    from repobrain_engine.hub._utils import run_git

    try:
        result = run_git(["rev-list", "--count", f"{last_sha}..HEAD"], cwd=workspace)
    except (FileNotFoundError, OSError):
        return None
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except (TypeError, ValueError):
        return None


def _load_degraded_status_modules(workspace: Path) -> list[str]:
    """Return modules marked partial/failed in status.json, if readable."""
    from repobrain_engine.hub.refresh_lifecycle import read_json_object

    payload = read_json_object(knowledge_root(workspace) / "status.json")
    modules = payload.get("modules") if payload else None
    if not isinstance(modules, dict):
        return []
    # A hand-edited or damaged entry can have any JSON type; skip only that entry.
    return sorted(
        module
        for module, state in modules.items()
        if isinstance(state, str) and state in {"partial", "failed"}
    )


def _parse_router_output(output: str) -> list[str]:
    """Parse the Router agent's structured output.

    Expected format::

        MODULES: module1, module2

    Falls back to treating each line as a module name if the format
    is not recognized (backward compatible with old Router output).
    """
    lines = output.splitlines()
    for line in lines:
        if line.strip().upper().startswith("MODULES:"):
            lines = line.strip()[len("MODULES:"):].split(",")
            break
    selected = []
    for raw in lines:
        name = re.sub(r"\s*\(.*?\)\s*", "", raw).strip(" -*#`").removesuffix(".md")
        if not name:
            continue
        if any(c in name for c in "\\:\x00") or any(
            not part or part.startswith(".") for part in name.split("/")
        ):
            raise ValueError("Invalid module selection from router.")
        if name not in selected:
            selected.append(name)
    if len(selected) > 3:
        raise ValueError("Module selection exceeded the three-module limit.")
    return selected


def _match_to_known_modules(
    raw_names: list[str], known: set[str]
) -> tuple[list[str], list[str]]:
    """Accept exact or unambiguous case-normalized matches and report the rest."""
    selected, missing = [], []
    for name in raw_names:
        matches = [name] if name in known else [k for k in known if k.casefold() == name.casefold()]
        if len(matches) == 1:
            selected.append(matches[0])
        else:
            missing.append(name)
    return list(dict.fromkeys(selected)), missing


def _load_project_context(
    rb_dir: Path,
    map_content: str = "",
    max_chars: int | None = None,
) -> str:
    """Load project-level docs (conventions, registry, map, etc.) into a single
    labelled section to be injected alongside per-module knowledge.
    """
    if max_chars is None:
        try:
            max_chars = int(os.environ.get("RB_ASK_PROJECT_CTX_MAX_CHARS", "15000"))
        except ValueError:
            max_chars = 15000
    if max_chars <= 0:
        return ""

    per_source_cap = max(1000, max_chars // 3)
    budget = max_chars
    parts: list[str] = []

    def _push(label: str, content: str) -> None:
        nonlocal budget
        if budget <= 0 or not content or not content.strip():
            return
        chunk = content[: min(per_source_cap, budget)]
        parts.append(f"### {label}\n{chunk}")
        budget -= len(chunk)

    file_sources: list[tuple[str, Path]] = [
        ("Project Conventions (.repobrain/conventions.md)", rb_dir / "conventions.md"),
        ("Document Index (.repobrain/document_index.md)", rb_dir / "document_index.md"),
    ]
    for label, path in file_sources:
        if budget <= 0:
            break
        if not path.is_file():
            continue
        try:
            _push(label, path.read_text(encoding="utf-8"))
        except OSError:
            continue

    if budget > 0 and map_content.strip():
        _push("Module Map (.repobrain/map.md)", map_content)

    file_sources_after_map: list[tuple[str, Path]] = [
        ("Module Registry (.repobrain/module_registry.md)", rb_dir / "module_registry.md"),
        ("Project Structure (.repobrain/structure.md)", rb_dir / "structure.md"),
    ]
    for label, path in file_sources_after_map:
        if budget <= 0:
            break
        if not path.is_file():
            continue
        try:
            _push(label, path.read_text(encoding="utf-8"))
        except OSError:
            continue

    if not parts:
        return ""
    return "## Project Context (project-wide reference docs)\n\n" + "\n\n".join(parts)


def _prepend_reader_failure_banner(answer: str, failed_modules: list[str]) -> str:
    """Keep ask-time coverage gaps visible even if synthesis omits them."""
    if not failed_modules:
        return answer
    banner = (
        "> ⚠ Partial answer: could not obtain findings for module(s): "
        f"{', '.join(failed_modules)}. The answer may not cover these modules; "
        "retry the question.\n\n"
    )
    return banner + answer


def _read_context_file(path: Path, label: str) -> str | None:
    """Read a context file and wrap it with a label for prompt injection."""
    if not path.exists() or not path.is_file():
        return None

    try:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None

    if not content:
        return None

    return f"--- {label} ---\n{content}"


def _fit_context_sources(sources: list[tuple[str, str]], budget: int) -> list[str]:
    """Return the ``(label, text)`` sources that fit ``budget``, in priority order.

    A source that does not fit leaves room for the smaller ones after it. The
    first such source then fills what is left with its beginning.
    """
    fitted: dict[int, str] = {}
    oversized: list[int] = []
    for index, (_, text) in enumerate(sources):
        if len(text) > budget:
            oversized.append(index)
            continue
        fitted[index] = text
        budget -= len(text)

    if oversized:
        logger.warning(
            "ask: context sources not included in full, RB_ASK_CONTEXT_MAX_CHARS is too small: %s",
            ", ".join(sources[index][0] for index in oversized),
        )
        marker = "\n... [truncated by RB_ASK_CONTEXT_MAX_CHARS]"
        label, text = sources[oversized[0]]
        room = budget - len(marker)
        if room > len(f"--- {label} ---\n"):
            fitted[oversized[0]] = text[:room] + marker

    return [fitted[index] for index in sorted(fitted)]


def _build_ask_context(workspace: Path, question: str = "") -> str:
    """Collect project context for Q&A with structure-first priority."""
    live_context = current_working_context().prompt
    context_parts: list[str] = [live_context] if live_context else []
    max_chars = int(os.environ.get("RB_ASK_CONTEXT_MAX_CHARS", "30000"))

    prioritized_sources = [
        (knowledge_root(workspace) / "structure.md", ".repobrain/structure.md"),
        (knowledge_root(workspace) / "conventions.md", ".repobrain/conventions.md"),
        (knowledge_root(workspace) / "knowledge_graph.md", ".repobrain/knowledge_graph.md"),
        (knowledge_root(workspace) / "rules.md", ".repobrain/rules.md"),
        (control_root(workspace) / "decisions" / "log.md", ".repobrain/decisions/log.md"),
        (workspace / "CONTEXT.md", "CONTEXT.md"),
        (workspace / "AGENTS.md", "AGENTS.md"),
        (knowledge_root(workspace) / "document_index.md", ".repobrain/document_index.md"),
        (knowledge_root(workspace) / "data_overview.md", ".repobrain/data_overview.md"),
        (knowledge_root(workspace) / "media_manifest.md", ".repobrain/media_manifest.md"),
    ]

    if question:
        q_lower = question.lower()
        boost_keywords = {
            "media": "media_manifest",
            "image": "media_manifest",
            "video": "media_manifest",
            "data": "data_overview",
            "csv": "data_overview",
            "json": "data_overview",
            "document": "document_index",
            "doc": "document_index",
            "readme": "document_index",
        }
        boosted: set[str] = set()
        for kw, label_fragment in boost_keywords.items():
            if kw in q_lower:
                boosted.add(label_fragment)
        if boosted:
            top: list[tuple[Path, str]] = []
            rest: list[tuple[Path, str]] = []
            for entry in prioritized_sources:
                if any(b in entry[1] for b in boosted):
                    top.append(entry)
                else:
                    rest.append(entry)
            prioritized_sources = top + rest

    memory_dir = control_root(workspace) / "memory"
    if memory_dir.exists():
        prioritized_sources.extend(
            (memory_file, f".repobrain/memory/{memory_file.name}")
            for memory_file in sorted(memory_dir.glob("*.md"))
        )

    rendered_sources = [
        (label, rendered)
        for path, label in prioritized_sources
        if (rendered := _read_context_file(path, label))
    ]
    budget = max_chars - sum(len(part) for part in context_parts)
    context_parts.extend(_fit_context_sources(rendered_sources, budget))

    return "\n\n".join(context_parts) if context_parts else "(no context available)"


def _is_structure_query(question: str) -> bool:
    """Heuristic for topology/structure/dependency style questions."""
    q = question.lower()
    keywords = {
        "依赖", "关系", "调用", "结构", "拓扑", "子图", "知识图谱", "谁调用", "路径",
        "dependency", "dependencies", "relation", "relations", "calls", "called by",
        "graph", "topology", "structure", "ownership", "impact",
    }
    return any(k in q for k in keywords)


def _build_graph_skill_context(workspace: Path, question: str) -> str | None:
    """Invoke Graph Skill and convert output to prompt-ready context block."""
    from repobrain_engine.skills.loader import load_skills

    tools: dict = {}
    load_skills(tools)
    query_graph = tools.get("query_graph")
    if not callable(query_graph):
        return None

    try:
        result = query_graph(question, max_hops=2, workspace=str(workspace))
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("ask: graph skill query failed: %s", redact_secrets(exc))
        return None

    max_chars = int(os.environ.get("RB_GRAPH_CONTEXT_MAX_CHARS", "8000"))
    max_chars = max(1000, max_chars)

    if isinstance(result, dict):
        payload = json.dumps(result, ensure_ascii=False, indent=2)
        if len(payload) > max_chars:
            payload = payload[:max_chars] + "\n... [truncated by RB_GRAPH_CONTEXT_MAX_CHARS]"
        return "--- graph_skill_context ---\n" + payload
    return f"--- graph_skill_context ---\n{result}"
