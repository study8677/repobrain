"""CLI entry points for RepoBrain Engine.

Provides:
- rb-context          → local, versioned evidence for coding agents
- rb-ask "question"   → ask the multi-agent cluster
- rb-refresh          → refresh the knowledge base (module agents self-learn)
- rb-mcp              → MCP server (see hub/mcp_server.py)
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
import traceback
from collections.abc import Sequence
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

from repobrain_engine._answer_format import WORKSPACE_CHANGE_SUFFIX
from repobrain_engine.hub._utils import redact_secrets
from repobrain_engine.hub.ask_result import AnswerResult


def _parse_args(
    parser: argparse.ArgumentParser,
    argv: Sequence[str] | None,
) -> argparse.Namespace:
    """Parse CLI arguments from an explicit argv list or sys.argv.

    Args:
        parser: Configured argument parser.
        argv: Optional explicit argv list without the executable name.

    Returns:
        Parsed argument namespace.
    """
    args = parser.parse_args(None if argv is None else list(argv))
    for name, value in vars(args).items():
        items = value if isinstance(value, list) else [value]
        if any(isinstance(item, str) and not item.strip() for item in items):
            option = next(action for action in parser._actions if action.dest == name)
            label = option.option_strings[0] if option.option_strings else name
            message = f"{label} cannot be empty or whitespace-only."
            if getattr(args, "json", False) or parser.prog == "rb-context" or getattr(args, "status", False):
                _json_failure(ValueError(message))
            parser.error(message)
    return args


def _run_ask_pipeline(
    workspace: Path, question: str, runner_settings: object = None
) -> AnswerResult:
    """Run the ask pipeline for CLI entry points."""
    import asyncio

    from repobrain_engine.hub.ask_pipeline import ask_result

    return asyncio.run(ask_result(workspace, question, runner_settings=runner_settings))


def _split_answer_sections(answer_text: str) -> dict[str, object]:
    """Split a rendered answer into ``{answer, sources, limitations}``.

    The pipeline returns a single Markdown string. The host-runner path
    appends ``Sources:`` / ``Limitations:`` blocks (see
    :meth:`HostRunnerAnswer.to_markdown`); the LLM/structured paths return
    free-form prose with no such headers. This best-effort splitter peels off
    those trailing blocks when present so programmatic callers get structured
    fields, and otherwise leaves the whole text as ``answer`` with empty lists.

    Args:
        answer_text: The rendered answer string from ``ask_pipeline``.

    Returns:
        A dict with ``answer`` (str), ``sources`` (list[str]), and
        ``limitations`` (list[str]).
    """
    sources: list[str] = []
    limitations: list[str] = []

    # Match a trailing "Limitations:" block, then a trailing "Sources:" block.
    # Order matters: strip Limitations (which follows Sources) first so the
    # Sources regex then sees a clean tail.
    def _pop_block(text: str, header: str) -> tuple[str, list[str]]:
        pattern = re.compile(
            rf"\n\n{re.escape(header)}:\n((?:- .*(?:\n|$))+)\Z"
        )
        match = pattern.search(text)
        if not match:
            return text, []
        items = [
            line[2:].strip()
            for line in match.group(1).splitlines()
            if line.startswith("- ")
        ]
        return text[: match.start()], [item for item in items if item]

    # The pipeline appends its warning after the host's structured Markdown.
    body = answer_text.removesuffix(WORKSPACE_CHANGE_SUFFIX)
    remaining, limitations = _pop_block(body, "Limitations")
    remaining, sources = _pop_block(remaining, "Sources")

    return {
        "answer": (remaining + answer_text[len(body):]).strip(),
        "sources": sources,
        "limitations": limitations,
    }


def _emit_ask_json(
    workspace: Path, question: str, answer_text: str | AnswerResult, *, partial: bool | None = None,
) -> None:
    """Print the ask result as a stable JSON envelope on stdout.

    Guarantees a machine-parseable object so LLM tool wrappers never have to
    scrape human-formatted text:

        {"answer": ..., "sources": [...], "limitations": [...],
         "workspace": ..., "question": ...}
    """
    payload = answer_text.as_dict() if isinstance(answer_text, AnswerResult) else _split_answer_sections(answer_text)
    payload["workspace"] = str(workspace)
    if partial is not None:
        payload["partial"] = partial
    payload["question"] = redact_secrets(question)
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _run_refresh_pipeline(workspace: Path, *, full: bool):
    """Run the refresh pipeline for CLI entry points."""
    import asyncio

    from repobrain_engine.hub.pipeline import refresh_pipeline

    return asyncio.run(
        refresh_pipeline(
            workspace=workspace,
            full=full,
        )
    )


def _diagnostic_log_path() -> Path:
    """Return the MCP diagnostic log path for actionable CLI errors."""
    try:
        from repobrain_engine.hub.mcp_server import _mcp_log_path

        return _mcp_log_path()
    except (ImportError, OSError, RuntimeError, ValueError):
        data_dir = os.environ.get("CLAUDE_PLUGIN_DATA_DIR", "").strip()
        if data_dir:
            base = Path(data_dir).expanduser()
        else:
            base = Path.home() / ".claude" / "plugins" / "data" / "repobrain-repobrain"
        return base / "rb-mcp.log"


def _debug_mode_enabled() -> bool:
    """Return whether full tracebacks should be printed."""
    value = os.environ.get("DEBUG_MODE", "")
    if value.strip().lower() in {"1", "true", "yes", "on"}:
        return True
    try:
        from repobrain_engine.config import settings

        return bool(settings.DEBUG_MODE)
    except (ImportError, OSError, RuntimeError, ValueError):
        return False


def _one_line_message(exc: BaseException) -> str:
    """Return an exception message without embedded newlines."""
    message = redact_secrets(exc).replace("\n", " ").replace("\r", " ").strip()
    return message or exc.__class__.__name__


def _suggestion_for_exception(exc: BaseException) -> str:
    """Return a short actionable suggestion for a CLI failure."""
    name = exc.__class__.__name__.lower()
    message = _one_line_message(exc).lower()
    if "timeout" in name or "timeout" in message or "timed out" in message:
        return "Try increasing RB_ASK_TIMEOUT_SECONDS or rerun rb doctor."
    if "connection" in name or "connect" in message or "provider" in message:
        return "Run rb doctor to check provider connectivity."
    if "permission" in name or "permission" in message:
        return "Check workspace file permissions, then rerun rb doctor."
    return "Run rb doctor for environment and knowledge-base diagnostics."


def _handle_unexpected_cli_exception(exc: Exception) -> None:
    """Print a compact actionable error, then optional debug traceback."""
    print(
        "Error: "
        f"{exc.__class__.__name__}: {_one_line_message(exc)}. "
        f"{_suggestion_for_exception(exc)} "
        f"Diagnostic log: {_diagnostic_log_path()}",
        file=sys.stderr,
    )
    if _debug_mode_enabled():
        detail = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        print(redact_secrets(detail), file=sys.stderr, end="")
    sys.exit(1)


@contextmanager
def _workspace_command(value: str, *, diagnostics: io.StringIO | None = None):
    """Keep request-local redaction active while formatting any failure."""
    from repobrain_engine.config import use_workspace_settings

    with ExitStack() as scope:
        try:
            try:
                workspace = Path(value).expanduser().resolve()
                if not workspace.is_dir():
                    raise ValueError(f"Workspace is not a directory: {workspace}")
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"Cannot resolve workspace: {exc}") from exc
            scope.enter_context(use_workspace_settings(workspace))
            yield workspace
        except KeyboardInterrupt:
            sys.exit(130)
        except Exception as exc:  # noqa: BLE001 - redact before leaving the workspace scope
            if diagnostics is not None:
                message = _one_line_message(exc)
                if not isinstance(exc, ValueError):
                    message = f"{type(exc).__name__}: {message}"
                error = {"error": message}
                if diagnostics.tell():
                    error["diagnostics"] = redact_secrets(diagnostics.getvalue().strip())
                print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
            elif isinstance(exc, ValueError):
                print(f"Error: {_one_line_message(exc)}", file=sys.stderr)
            else:
                _handle_unexpected_cli_exception(exc)
            sys.exit(1)


def ask_main(argv: Sequence[str] | None = None) -> None:
    """Entry point for ``rb-ask``.

    Args:
        argv: Optional explicit argv list without the executable name.
    """

    parser = argparse.ArgumentParser(
        prog="rb-ask",
        description="Ask the RepoBrain multi-agent cluster a question",
    )
    parser.add_argument("question", help="Natural language question about the project")
    parser.add_argument("--workspace", default=".", help="Project root (default: cwd)")
    parser.add_argument("--project", help="Explicitly send selected project evidence to the workspace's model.")
    parser.add_argument("--repo", action="append", dest="repos", help="Limit a project answer to selected members.")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a machine-readable JSON envelope "
        "{answer, sources, limitations, workspace, question} instead of "
        "human-formatted text. Errors are also emitted as JSON on stderr. "
        "Use this when an LLM or script calls rb-ask programmatically.",
    )
    parser.add_argument(
        "--profile",
        default=None,
        metavar="NAME",
        help="Use a named host-runner profile for this call only. Profiles are "
        "read from ~/.config/repobrain/profiles.json (override the path with "
        "RB_RUNNER_PROFILES). The project .env and scheduled refreshes keep "
        "their own settings.",
    )
    args = _parse_args(parser, argv)

    if args.repos and not args.project:
        if args.json:
            _json_failure(ValueError("--repo requires --project for explicit model answers"))
        parser.error("--repo requires --project for explicit model answers")
    diagnostics = io.StringIO() if args.json else None
    with _workspace_command(args.workspace, diagnostics=diagnostics) as workspace:
        # Only the standalone CLI owns these streams. Buffer nested readers
        # and provider retries so even a late failure has a single JSON error.
        with ExitStack() as streams:
            if diagnostics is not None:
                streams.enter_context(redirect_stdout(diagnostics))
                streams.enter_context(redirect_stderr(diagnostics))
            runner_settings = None
            if args.profile is not None:
                from repobrain_engine.hub.runner_profiles import (
                    get_profile,
                    settings_with_profile,
                    validate_profile_settings,
                )

                profile = get_profile(args.profile)
                runner_settings = settings_with_profile(profile)
                validate_profile_settings(profile, runner_settings)
            partial = None
            if args.project is not None:
                from contextlib import nullcontext

                from repobrain_engine.config import use_request_settings
                from repobrain_engine.hub.task_context import project_answer

                profile_scope = (
                    use_request_settings(runner_settings)
                    if runner_settings is not None
                    else nullcontext()
                )
                with profile_scope:
                    answer_text, partial = project_answer(
                        workspace, args.question, args.project, args.repos
                    )
            elif runner_settings is not None:
                answer_text = _run_ask_pipeline(
                    workspace, args.question, runner_settings=runner_settings
                )
            else:
                answer_text = _run_ask_pipeline(workspace, args.question)
        if diagnostics is not None:
            _emit_ask_json(workspace, args.question, answer_text, partial=partial)
            if diagnostics.tell():
                print(redact_secrets(diagnostics.getvalue()), file=sys.stderr, end="")
        else:
            print(answer_text)
    if partial:
        sys.exit(3)


def _workspace_arg(values: list[str] | None) -> Path | list[Path]:
    roots = [Path(value).expanduser().resolve() for value in values or ["."]]
    return roots if len(roots) > 1 else roots[0]


def _scope_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", action="append", help="Workspace directory (repeat for independent Git roots)")
    parser.add_argument("--project", help="Trusted project manifest (JSON file)")
    parser.add_argument("--repo", action="append", dest="repos", help="Select member ID (repeatable)")


def _report(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    if payload.get("partial"):
        sys.exit(3)


def _json_failure(exc: Exception) -> None:
    message = _one_line_message(exc)
    print(json.dumps({"error": message}, ensure_ascii=False), file=sys.stderr)
    sys.exit(1)


def context_main(argv: Sequence[str] | None = None) -> None:
    """Return scoped local evidence. Never invoke a model or refresh a checkout."""
    parser = argparse.ArgumentParser(prog="rb-context", description=context_main.__doc__)
    _scope_options(parser)
    parser.add_argument("question", nargs="?", help="Task description (uses context.v2 by default)")
    parser.add_argument("--task", help="Task text to tokenize when no exact anchors are given")
    parser.add_argument("--anchor", dest="anchors", action="append", help="Literal symbol, route, event or error (repeatable)")
    parser.add_argument("--file", dest="files", action="append", help="Seed file, repo:path for a project (repeatable)")
    parser.add_argument("--expand", action="append", help="Expand a current evidence ref (repeatable)")
    parser.add_argument("--impact", action="store_true", help="Trace potential contract consumers")
    parser.add_argument("--schema", choices=("context.v1", "context.v2"),
                        help="Select context.v2 for published AI analysis, coverage and continuations.")
    parser.add_argument("--cursor", help="Resume a context.v2 query with the original inputs.")
    parser.add_argument("--budget", type=int, default=6000, help="Total JSON character budget (512–100000)")
    parser.add_argument("--json", action="store_true", help="JSON is the default and only format")
    args = _parse_args(parser, argv)
    if args.question is not None and args.task is not None:
        parser.error("Use a positional question or --task, not both.")
    schema = args.schema or ("context.v2" if args.question is not None else "context.v1")
    try:
        from repobrain_engine.hub.context_pipeline import query_context
        _report(query_context(
            _workspace_arg(args.workspace), task=args.question or args.task or "", anchors=args.anchors, files=args.files,
            project=args.project, repos=args.repos, expand=args.expand,
            impact=args.impact, budget=args.budget, schema=schema, cursor=args.cursor,
        ))
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001 - emit a redacted CLI error for any backend
        _json_failure(exc)


def refresh_main(argv: Sequence[str] | None = None) -> None:
    """Entry point for ``rb-refresh``.

    Args:
        argv: Optional explicit argv list without the executable name.
    """

    parser = argparse.ArgumentParser(
        prog="rb-refresh",
        description="Refresh the RepoBrain knowledge base",
    )
    _scope_options(parser)
    parser.add_argument("--jobs", type=int, help="Concurrent project refreshes (default: 2)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scan-only", action="store_true", help="Build static indexes without a model")
    mode.add_argument("--facts", action="store_true", help="Build searchable AI analysis with source citations")
    parser.add_argument("--status", action="store_true", help="Report Git and knowledge versions without refreshing")
    parser.add_argument(
        "--full",
        action="store_true",
        help="Force a new complete knowledge-base rebuild (default: update automatically)",
    )
    args = _parse_args(parser, argv)

    if args.status and (args.full or args.scan_only or args.facts or args.jobs is not None):
        parser.error("--status cannot be combined with --full, --scan-only, --facts or --jobs")
    if (len(args.workspace or []) > 1 or args.status or args.project is not None
            or args.repos or args.scan_only or args.facts or args.jobs is not None):
        from repobrain_engine.hub.project_pipeline import (
            project_status,
            refresh_project,
        )
        try:
            workspace = _workspace_arg(args.workspace)
            if args.status:
                _report(project_status(workspace, project=args.project, repos=args.repos))
            else:
                _report(refresh_project(
                    workspace, project=args.project, repos=args.repos, full=args.full,
                    scan_only=args.scan_only, facts=args.facts, jobs=args.jobs if args.jobs is not None else 2,
                ))
            return
        except KeyboardInterrupt:
            sys.exit(130)
        except Exception as exc:  # noqa: BLE001 - emit a redacted CLI error for any backend
            _json_failure(exc)
    with _workspace_command(args.workspace[0] if args.workspace else ".") as workspace:
        status = _run_refresh_pipeline(
            workspace=workspace,
            full=args.full,
        )
        from repobrain_engine.hub.refresh_result import format_refresh_result

        print(format_refresh_result(status))
        if getattr(status, "exit_code", 0) != 0:
            sys.exit(int(status.exit_code))


def mcp_main(argv: Sequence[str] | None = None) -> None:
    """Entry point for ``rb-mcp``.

    Args:
        argv: Optional explicit argv list without the executable name.
    """
    from repobrain_engine.hub.mcp_server import main as mcp_server_main

    if argv is None:
        mcp_server_main()
        return

    original_argv = sys.argv[:]
    try:
        sys.argv = ["rb-mcp", *list(argv)]
        mcp_server_main()
    finally:
        sys.argv = original_argv


def _dispatch_main(argv: Sequence[str] | None, prog: str) -> None:
    """Dispatch a subcommand-oriented module entrypoint.

    Args:
        argv: Optional explicit argv list without the executable name.
        prog: Program name shown in argparse help.
    """
    parser = argparse.ArgumentParser(
        prog=prog,
        description="RepoBrain engine command dispatcher",
    )
    parser.add_argument(
        "command",
        choices=("ask", "context", "refresh", "mcp"),
        help="Engine command to run",
    )
    tokens = sys.argv[1:] if argv is None else list(argv)
    parsed = parser.parse_args(tokens[:1])
    remainder = tokens[1:]

    if parsed.command == "ask":
        ask_main(remainder)
        return
    if parsed.command == "context":
        context_main(remainder)
        return
    if parsed.command == "refresh":
        refresh_main(remainder)
        return
    mcp_main(remainder)


def engine_main(argv: Sequence[str] | None = None) -> None:
    """Entry point for ``python -m repobrain_engine``.

    Args:
        argv: Optional explicit argv list without the executable name.
    """
    _dispatch_main(argv, "repobrain_engine")


def hub_main(argv: Sequence[str] | None = None) -> None:
    """Entry point for ``python -m repobrain_engine.hub``.

    Args:
        argv: Optional explicit argv list without the executable name.
    """
    _dispatch_main(argv, "repobrain_engine.hub")
