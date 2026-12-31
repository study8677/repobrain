"""
RepoBrain CLI – rb init <target_dir>

Copies portable RepoBrain context files into any project directory so AI IDEs
can share the same repository knowledge entrypoints.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from contextlib import nullcontext
from importlib import resources as importlib_resources
from importlib.util import find_spec
from pathlib import Path
from typing import Final

import typer
from rich.console import Console
from rich.panel import Panel
from rich.text import Text
from rich.tree import Tree

from rb_cli.doctor_provider import check_provider as _check_provider
from rb_cli.doctor_provider import (
    configuration_source,
    provider_routes,
    validate_engine_settings,
)
from rb_cli.doctor_provider import load_workspace_env as _load_workspace_env
from rb_cli.host_adapters import check_host_adapters, install_lock, plan_init
from rb_cli.reader import append_to_memory

# Use a group (rich_markup_mode) so subcommands like `rb init` are not
# flattened into the root command by Typer's single-command optimisation.
app = typer.Typer(
    name="rb",
    help="RepoBrain – inject portable AI repository context into any project.",
    add_completion=False,
    no_args_is_help=True,
    rich_markup_mode="rich",
)
console = Console()

_CONFIG_HINT: Final = (
    "configure .env (see INSTALL.md), or run /repobrain:rb-setup (Claude Code) "
    "or /rb-setup (Codex CLI)"
)


class _Command(typer.core.TyperCommand):
    """Validate explicit values before path conversion or engine dispatch."""

    def invoke(self, ctx: typer.Context):
        as_json = bool(ctx.params.get("json_output") or self.name == "context" or ctx.params.get("status"))
        for name, value in ctx.params.items():
            if ctx.get_parameter_source(name).name != "COMMANDLINE":
                continue
            items = value if isinstance(value, (list, tuple)) else [value]
            if any(isinstance(item, str) and not item.strip() for item in items):
                label = name.replace("_", " ").capitalize()
                _emit_cli_error(f"{label} cannot be empty or whitespace-only.", json_output=as_json, exit_code=2)
        try:
            return super().invoke(ctx)
        except typer.Exit:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            # Path.expanduser() and symlink loops can also raise RuntimeError.
            _emit_cli_error(str(exc), json_output=as_json, exit_code=1)


# ── Helpers ─────────────────────────────────────────────────────────


def _get_templates_dir() -> Path:
    """Return the absolute path to the bundled templates/ directory.

    Works both in editable installs and built wheels because hatch
    force-includes the directory into the package.
    """
    pkg_root = importlib_resources.files("rb_cli")
    templates = pkg_root / "templates"
    # importlib.resources may return a Traversable; resolve to a real Path.
    return Path(str(templates))


_REPO_ROOT = Path(__file__).resolve().parents[3]  # cli/src/rb_cli/cli.py → repo root
_ENGINE_SCRIPTS: Final[dict[str, str]] = {
    "ask": "rb-ask",
    "context": "rb-context",
    "refresh": "rb-refresh",
    "mcp": "rb-mcp",
}
_INSTALL_ENGINE_HINT: Final[str] = (
    "pip install ./engine or pip install "
    "\"git+https://github.com/study8677/repobrain.git#subdirectory=engine\""
)


def _run_hub(workspace: Path, *args: str) -> int:
    """Run a supported engine-backed command.

    Args:
        workspace: Target project root.
        *args: Command name followed by command-specific arguments.

    Returns:
        Exit code from the delegated engine process.
    """
    import subprocess

    if not args:
        console.print("[red]No engine command provided.[/red]")
        return 1

    command = args[0]
    script_name = _ENGINE_SCRIPTS.get(command)
    if script_name is None:
        console.print(f"[red]Unsupported engine command: {command}[/red]")
        return 1

    engine_args = list(args[1:])
    # Options have to come before "--"; everything after it is a literal argument.
    options_end = engine_args.index("--") if "--" in engine_args else len(engine_args)
    engine_args[options_end:options_end] = ["--workspace", str(workspace)]

    script_path = shutil.which(script_name)
    if command == "context" and not script_path:
        # Codex can invoke rb by absolute path with the venv absent from PATH.
        script_path = shutil.which(script_name, path=str(Path(sys.executable).parent))
    if script_path:
        cmd = [script_path, *engine_args]
        return subprocess.run(cmd, check=False).returncode

    engine_dir = _REPO_ROOT / "engine"
    if (engine_dir / "repobrain_engine" / "__main__.py").exists():
        cmd = [
            sys.executable,
            "-m",
            "repobrain_engine",
            command,
            *engine_args,
        ]
        return subprocess.run(cmd, cwd=str(engine_dir), check=False).returncode

    console.print(f"[red]Engine not installed. Install: {_INSTALL_ENGINE_HINT}[/red]")
    return 1


def _mcp_log_path() -> Path:
    """Return the rb-mcp diagnostic log path without importing the engine."""
    data_dir = os.environ.get("CLAUDE_PLUGIN_DATA_DIR", "").strip()
    if data_dir:
        base = Path(data_dir).expanduser()
    else:
        base = Path.home() / ".claude" / "plugins" / "data" / "repobrain-repobrain"
    return base / "rb-mcp.log"


def _engine_is_available() -> tuple[bool, str]:
    """Return whether the engine can be invoked and the human-readable source."""
    script = shutil.which("rb-ask")
    if script:
        return True, f"rb-ask at {script}"
    if find_spec("repobrain_engine") is not None:
        return True, "repobrain_engine importable"
    return False, f"not found; install: {_INSTALL_ENGINE_HINT}"


def _doctor_git(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Read Git without inheriting stdin or a platform-specific encoding."""
    return subprocess.run(
        ["git", *args], cwd=str(workspace), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=5, check=False,
    )


def _git_commit_lag(workspace: Path, *, root: Path | None = None) -> str:
    """Return a human-readable freshness summary against git HEAD."""
    try:
        inside = _doctor_git(workspace, "rev-parse", "--is-inside-work-tree")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"git skipped ({type(exc).__name__})"
    if inside.returncode or inside.stdout.strip() != "true":
        return "git freshness skipped (not a git repository)"

    control = workspace / ".repobrain"
    if (control / "current.json").exists() or (control / "generations").is_dir():
        root = root or _active_knowledge_root(workspace)
        if root == control / "unavailable":
            return "no knowledge matches the current commit; run rb-refresh"
        try:
            snapshot = json.loads((root / "snapshot.json").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return f"snapshot.json unreadable ({type(exc).__name__})"
        head = snapshot.get("head_sha") if isinstance(snapshot, dict) else None
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
            return "snapshot.json contains an invalid commit"
        from repobrain_engine.hub.versions import workspace_head
        if head != workspace_head(workspace):
            return f"knowledge from ancestor commit {head[:12]}; run rb-refresh to update knowledge"
        return "0 commit(s) behind HEAD (knowledge matches current commit)"

    try:
        last_sha = (control / ".last_refresh_sha").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ".last_refresh_sha missing"
    except (OSError, UnicodeError) as exc:
        return f".last_refresh_sha unreadable ({type(exc).__name__})"
    if not last_sha:
        return ".last_refresh_sha empty"
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", last_sha):
        return ".last_refresh_sha invalid"
    try:
        result = _doctor_git(workspace, "rev-list", "--left-right", "--count", f"{last_sha}...HEAD")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"git freshness unavailable ({type(exc).__name__})"
    if result.returncode:
        return f"git freshness unavailable (git rev-list exited {result.returncode})"
    counts = result.stdout.strip().split()
    if len(counts) != 2 or not all(count.isdecimal() for count in counts):
        return "git freshness unavailable (invalid count)"
    ahead, behind = (int(count) for count in counts)
    if ahead == 0 and behind == 0:
        return "0 commit(s) behind HEAD"
    if ahead == 0:
        return f"{behind} commit(s) behind HEAD"
    if behind == 0:
        return (
            f"knowledge from newer commit {last_sha[:12]} "
            f"({ahead} commit(s) ahead of HEAD); run rb-refresh to update knowledge"
        )
    return (
        f"knowledge from divergent commit {last_sha[:12]} "
        f"({ahead} commit(s) ahead, {behind} commit(s) behind HEAD); "
        "run rb-refresh to update knowledge"
    )


def _active_knowledge_root(workspace: Path) -> Path:
    """Resolve exact or ancestor knowledge; legacy flat data needs no engine."""
    control = workspace / ".repobrain"
    if (control / "current.json").exists() or (control / "generations").is_dir():
        try:
            from repobrain_engine.config import Settings
            from repobrain_engine.hub.refresh_lifecycle import generation_config
            from repobrain_engine.hub.versions import (
                select_ask_generation,
                workspace_head,
            )

            head = workspace_head(workspace)
            config = generation_config(Settings(
                PROJECT_ROOT=str(workspace.resolve()), _env_file=str(workspace / ".env")
            ))
            selected = select_ask_generation(workspace, head, config) if head else None
            if selected is not None:
                return control / "generations" / selected["generation"]
            return control / "unavailable"
        except ImportError:
            # CLI-only installations cannot validate the engine's versions.
            return control / "unavailable"
    return control


def _status_health(root: Path) -> str:
    """Read failure counts from the generation selected for this check."""
    try:
        payload = json.loads((root / "status.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "status.json missing"
    except (ValueError, OSError) as exc:
        return f"status.json unreadable ({type(exc).__name__})"
    if not isinstance(payload, dict):
        return "status.json unreadable (not an object)"

    counts = {}
    for name in ("modules", "groups"):
        values = payload.get(name, {})
        if not isinstance(values, dict) or any(
            state not in ("success", "skipped", "partial", "failed", "unresolved")
            for state in values.values()
        ):
            return f"status.json unreadable (invalid {name})"
        counts[name] = sum(state not in ("success", "skipped") for state in values.values())
    detail = (
        f"{counts['modules']} partial/failed module(s), "
        f"{counts['groups']} partial/failed group(s)"
    )
    if payload.get("overall_status", "success") != "success":
        return f"refresh incomplete, {detail}"
    return detail


def _current_scan_only_health(workspace: Path) -> tuple[str, str] | None:
    """Use the engine's read-only validation for a published scan-only index."""
    if not (workspace / ".repobrain" / "current.json").is_file():
        return None
    try:
        from repobrain_engine.hub.project_pipeline import describe_checkout

        status = describe_checkout(workspace)
        if status["state"] != "indexed" or status["scan_only"] is not True:
            return None
        from repobrain_engine.hub.context_index import load_checkout

        status = load_checkout("doctor", workspace, []).metadata()
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        # Keep normal knowledge warnings for unavailable engines and invalid indexes.
        return None
    if status["state"] != "indexed" or status["scan_only"] is not True:
        return None
    detail = (
        "scan-only index matches current commit; rb-context can use it; "
        "no model-generated documents"
    )
    if status["dirty"]:
        return "⚠", f"{detail}; working tree has uncommitted changes"
    return "✓", detail


def _knowledge_health(workspace: Path) -> tuple[str, str]:
    """Check .repobrain artifact existence and health summaries."""
    control_dir = workspace / ".repobrain"
    scan_only_health = _current_scan_only_health(workspace)
    if scan_only_health is not None:
        return scan_only_health
    rb_dir = _active_knowledge_root(workspace)
    map_path = rb_dir / "map.md"
    agents_dir = rb_dir / "agents"
    missing = [
        label
        for label, exists in (
            (".repobrain/", control_dir.is_dir()),
            ("map.md", map_path.is_file()),
            ("agents/", agents_dir.is_dir()),
        )
        if not exists
    ]
    existence = "artifacts present" if not missing else f"missing {', '.join(missing)}"
    lag = _git_commit_lag(workspace, root=rb_dir)
    status = _status_health(rb_dir)
    degraded = not lag.startswith("0 commit(s)") and not lag.startswith(
        "git freshness skipped"
    )
    degraded = degraded or not status.startswith(
        "0 partial/failed module(s), 0 partial/failed group(s)"
    )
    prefix = "⚠" if missing or degraded else "✓"
    return prefix, f"{existence}; {lag}; {status}"


def _doctor_print(message: str) -> None:
    """Print doctor output literally, without Rich markup or link wrapping."""
    console.print(Text(message), soft_wrap=True)


def _shell_quote(path: Path) -> str:
    """Quote a path for a printed command, leaving ordinary paths unchanged."""
    if os.name == "nt":
        # list2cmdline would leave cmd.exe metacharacters such as & unquoted.
        text = str(path)
        return text if re.fullmatch(r"[\w\\/:.~-]+", text) else f'"{text}"'
    return shlex.quote(str(path))

# ── Commands ────────────────────────────────────────────────────────


@app.command("init", cls=_Command)
def init_cmd(
    target_dir: str = typer.Argument(
        ...,
        help="Directory to inject RepoBrain context into.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite unmanaged templates. Host customizations outside managed blocks are preserved.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview file changes without writing."),
    json_output: bool = typer.Option(
        False, "--json", help="List template actions as JSON.",
    ),
) -> None:
    """Inject RepoBrain context files into TARGET_DIR."""

    target = Path(target_dir).expanduser()
    if target.is_symlink():
        _emit_cli_error(f"Refusing symlink at {target}", json_output=json_output, exit_code=1)
    target = target.resolve()

    # ── Pre-flight checks ───────────────────────────────────────────
    if target.exists() and not target.is_dir():
        if json_output:
            _emit_cli_error(f"Target is not a directory: {target}", json_output=True, exit_code=1)
        console.print(
            Text.assemble(("✗", "bold red"), f" Target is not a directory: {target}"),
            soft_wrap=True,
        )
        raise typer.Exit(code=1)
    templates = _get_templates_dir()
    if not templates.is_dir():
        _emit_cli_error("Templates directory not found. Check the CLI installation.",
                        json_output=json_output, exit_code=1)

    with nullcontext() if dry_run else install_lock(target):
        changes = plan_init(templates, target, force=force)
        actions = {c.path.relative_to(target).as_posix(): c.action for c in changes}
        if not dry_run:
            for change in changes:
                change.apply()

    if json_output:
        typer.echo(json.dumps({"dry_run": dry_run, "files": actions}, indent=2))
        return
    if dry_run:
        typer.echo("Dry run (no files written)")
        for name, action in actions.items():
            typer.echo(f"{action:9}  {name}")
        return

    # ── Success panel ───────────────────────────────────────────────
    tree = Tree(f"[bold green]{target.name}/[/bold green]")
    for path_str, action in actions.items():
        if action != "unchanged" and not path_str.startswith("artifacts/"):
            tree.add(Text(f"{action} {path_str}", style="dim"))
    artifacts_node = tree.add("[bold green]artifacts/[/bold green]")
    artifacts_node.add("[dim]logs/[/dim]")

    console.print()
    if not force:
        console.print("[dim]Custom text is preserved. Use --force to reset unmanaged templates.[/dim]")
    console.print(tree)
    console.print()

    next_steps = Text.assemble(
        ("Next steps:\n\n", "bold"),
        ("  1. ", "bold cyan"),
        ("cd ", ""),
        (_shell_quote(target), "bold"),
        ("\n", ""),
        ("  2. ", "bold cyan"),
        ("Open the directory in your AI IDE (Cursor, VS Code, Windsurf…)\n", ""),
        ("  3. ", "bold cyan"),
        ("Use rb-context for local evidence when the engine is installed.\n", ""),
    )

    console.print(
        Panel(
            next_steps,
            title="[bold green]✔ RepoBrain initialized[/bold green]",
            border_style="green",
            padding=(1, 2),
        ),
    )


# ── Version ──────────────────────────────────────────────────────────


@app.command("version")
def version_cmd() -> None:
    """Print the CLI version."""
    from rb_cli import __version__

    console.print(f"[bold cyan]rb[/bold cyan] v{__version__}")


# ── Hub Commands ─────────────────────────────────────────────────────


@app.command("ask", cls=_Command)
def ask_cmd(
    question: str = typer.Argument(..., help="Question about the project."),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    project: str | None = typer.Option(None, "--project", help="Send selected project evidence to the workspace model."),
    repo: list[str] | None = typer.Option(None, "--repo", help="Limit project evidence to these members."),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit a machine-readable JSON envelope for programmatic callers.",
    ),
) -> None:
    """Ask a question about the project (requires LLM)."""
    workspace_path = Path(workspace).expanduser().resolve()
    # The engine would read a question such as "--json" as one of its own options.
    literal = question.startswith("-")
    args = ["ask", *([] if literal else [question]), *_scope_args(project, repo)]
    if json_output:
        args.append("--json")
    if literal:
        args.extend(["--", question])
    code = _run_hub(workspace_path, *args)
    raise typer.Exit(code=code)


def _scope_args(project: str | None, repo: list[str] | None) -> list[str]:
    args = ["--project", str(Path(project).expanduser().resolve())] if project is not None else []
    for alias in repo or []:
        args.extend(["--repo", alias])
    return args


def _run_scoped(workspace: list[str] | None, args: list[str]) -> int:
    paths = [Path(value).expanduser().resolve() for value in workspace or ["."]]
    for member in paths[:-1]:
        args.extend(["--workspace", str(member)])
    return _run_hub(paths[-1], *args)


@app.command("context", cls=_Command)
def context_cmd(
    question: str | None = typer.Argument(None, help="Business task to look up locally; defaults to the context.v2 JSON schema."),
    workspace: list[str] | None = typer.Option(None, "--workspace", "-w", help="Repeat for independent Git roots."),
    project: str | None = typer.Option(None, "--project"),
    repo: list[str] | None = typer.Option(None, "--repo"),
    task: str | None = typer.Option(None, "--task", help="Business task to look up; defaults to the context.v1 JSON schema. Use either the positional question or --task, not both."),
    anchor: list[str] | None = typer.Option(None, "--anchor", help="Literal symbol, route, event or error (repeatable)."),
    file: list[str] | None = typer.Option(None, "--file", help="Seed file, repo:path for a project (repeatable)."),
    expand: list[str] | None = typer.Option(None, "--expand", help="Expand a current evidence ref (repeatable)."),
    budget: int = typer.Option(6000, "--budget", help="Total JSON character budget (512–100000)."),
    impact: bool = typer.Option(False, "--impact", help="Trace potential contract consumers."),
    schema: str | None = typer.Option(None, "--schema", help="Explicit context.v1 or context.v2 schema; overrides the default selected by the input form."),
    cursor: str | None = typer.Option(None, "--cursor", help="Resume with the original task and scope."),
    json_output: bool = typer.Option(False, "--json", help="JSON is the default format."),
) -> None:
    """Get local code evidence without a model. Positional questions default to context.v2; --task defaults to context.v1; --schema overrides either."""
    args = ["context", *_scope_args(project, repo), "--budget", str(budget)]
    if question is not None:
        if task is not None:
            raise typer.BadParameter("Use either a question or --task.")
        task = question
        schema = schema or "context.v2"
    if schema is not None:
        args.extend(["--schema", schema])
    if cursor is not None:
        args.append(f"--cursor={cursor}")
    if task is not None:
        args.append(f"--task={task}")
    for flag, values in (("--anchor", anchor), ("--file", file), ("--expand", expand)):
        for value in values or []:
            args.append(f"{flag}={value}")
    if impact:
        args.append("--impact")
    if json_output:
        args.append("--json")
    raise typer.Exit(code=_run_scoped(workspace, args))


@app.command("refresh", cls=_Command)
def refresh_cmd(
    workspace: list[str] | None = typer.Option(None, "--workspace", "-w", help="Repeat for independent Git roots."),
    project: str | None = typer.Option(None, "--project"),
    repo: list[str] | None = typer.Option(None, "--repo"),
    status: bool = typer.Option(
        False,
        "--status",
        help="Report Git and knowledge versions without refreshing; cannot be combined with --full, --scan-only, --facts, or --jobs.",
    ),
    scan_only: bool = typer.Option(
        False,
        "--scan-only",
        help="Build static indexes without invoking a model; cannot be combined with --facts or --status.",
    ),
    facts: bool = typer.Option(
        False,
        "--facts",
        help="Build source-linked AI knowledge using a configured model; cannot be combined with --scan-only or --status.",
    ),
    jobs: int | None = typer.Option(
        None,
        "--jobs",
        help="Concurrent project refreshes (default: 2); cannot be combined with --status.",
    ),
    full: bool = typer.Option(
        False,
        "--full",
        help="Force a new complete rebuild instead of automatic updating.",
    ),
) -> None:
    """Automatically build, update or resume project knowledge in .repobrain/."""
    args: list[str] = ["refresh", *_scope_args(project, repo)]
    if status:
        args.append("--status")
    if scan_only:
        args.append("--scan-only")
    if facts:
        args.append("--facts")
    if jobs is not None:
        args.extend(["--jobs", str(jobs)])
    if full:
        args.append("--full")
    code = _run_scoped(workspace, args)
    raise typer.Exit(code=code)


def _doctor_living(workspace: Path, engine_ok: bool) -> bool:
    """Print advisory adapter issues and block on corrupt knowledge stores."""
    templates = _get_templates_dir()
    problems = check_host_adapters(templates)
    if problems:
        _doctor_print(f"✗ Bundled host adapters: {problems}")
    else:
        issues = check_host_adapters(workspace, canonical_dir=templates)
        if issues:
            detail = ", ".join(f"{name} ({issue})" for name, issue in issues.items())
            _doctor_print(f"⚠ Host adapters: {detail}. Run rb init to synchronize.")
        else:
            _doctor_print("✓ Host adapters: managed commands are consistent")
    if not engine_ok or find_spec("repobrain_engine") is None:
        _doctor_print("⚠ Living knowledge: engine module unavailable")
        return bool(problems)
    try:
        report = _import_living_knowledge().diagnose_living_knowledge(workspace)
    except (RuntimeError, OSError, ValueError) as exc:
        _doctor_print(f"✗ Living knowledge: {_redact_cli_error(str(exc))}")
        return True
    _print_living_diagnosis(report)
    return bool(problems) or report["status"] == "error"


def _print_living_diagnosis(report: dict) -> None:
    status = report["status"]
    prefix = {"ok": "✓", "warning": "⚠", "error": "✗"}[status]
    presence = "present" if report["store_present"] else "absent"
    _doctor_print(f"{prefix} Living knowledge: {status}, store {presence}, schema v{report['schema_version']}")
    for name, info in report["files"].items():
        if info.get("migration_needed"):
            _doctor_print(f"⚠ {name}: migration needed. Preview with rb migrate --dry-run")
        if info.get("errors_truncated"):
            _doctor_print(f"⚠ {name}: diagnostic error limit reached, results truncated")
        for error in info["errors"]:
            _doctor_print(f"✗ {name}: {error['message']}")
    if report["store_present"]:
        if report["legacy"]["rules_present"] and not report["files"]["rules.md"]["nonempty"]:
            _doctor_print("⚠ rules.md is empty or unreadable")
        counts = ", ".join(f"{key}={value}" for key, value in report["freshness"].items())
        _doctor_print(f"Freshness: {counts}, low confidence={len(report['low_confidence'])}, "
                      f"decayed={len(report['decayed'])}")
        for skew in report.get("clock_skew", []):
            _doctor_print(f"⚠ {skew['file']} {skew['id']}: future timestamps {', '.join(skew['fields'])}")
        if report.get("duplicate_checks_truncated"):
            _doctor_print("⚠ Near duplicate comparisons truncated")
        for pair in report["near_duplicates"]:
            _doctor_print(f"⚠ Near duplicates: {', '.join(pair['ids'])} ({pair['match_score']})")
        for warning in report.get("advisory_warnings", []):
            _doctor_print(f"⚠ {warning}")
        for check in report["guardrail_regex_checks"]:
            if check["warning"]:
                _doctor_print(f"⚠ Guardrail {check['id']}: {check['warning']}")
        legacy = report["legacy"]
        _doctor_print(f"Legacy alignment: rules.md present={legacy['rules_present']}, "
                      f"decisions/log.md matched={legacy['matched']}, "
                      f"legacy only={len(legacy['legacy_only'])}, structured only={len(legacy['structured_only'])}")


@app.command("doctor", cls=_Command)
def doctor_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    check_provider: bool = typer.Option(
        False, "--check-provider",
        help="Probe the ask provider using its configured credentials. "
             "仅使用已配置的凭据检查问答服务，默认离线。",
    ),
) -> None:
    """Diagnose RepoBrain locally. Use --check-provider for a connectivity check."""
    workspace_path = Path(workspace).expanduser().resolve()
    if not workspace_path.is_dir():
        raise ValueError(f"Workspace is not a directory: {workspace_path}")
    engine_ok, engine_detail = _engine_is_available()
    _doctor_print(f"{'✓' if engine_ok else '✗'} Engine install: {engine_detail}")
    blocking = not engine_ok

    try:
        env_exists, values, user_applied = _load_workspace_env(workspace_path)
        if find_spec("repobrain_engine") is not None:
            validate_engine_settings(workspace_path)
        else:
            _doctor_print("⚠ Engine module unavailable. Only provider fields can be checked.")
        routes = provider_routes(values)
        source = configuration_source(env_exists, values, user_applied)
        if routes.problem:
            _doctor_print(f"✗ {source} config: {routes.problem}; {_CONFIG_HINT}")
            blocking = True
        elif routes.ask == "unconfigured":
            reason = ".env missing" if not env_exists else "missing API or host configuration"
            _doctor_print(f"✗ .env config: {reason}; {_CONFIG_HINT}")
            blocking = True
        else:
            fields = []
            if routes.ask in {"codex", "generic"}:
                fields.append(f"RB_HOST_RUNNER={routes.ask}")
            if "api" in {routes.ask, routes.refresh}:
                fields.extend([
                    "OPENAI_BASE_URL=" + ("configured" if values.get("OPENAI_BASE_URL") else "default"),
                    "OPENAI_API_KEY=" + ("configured" if values.get("OPENAI_API_KEY") else "absent"),
                    "OPENAI_MODEL=" + ("configured" if values.get("OPENAI_MODEL") else "default"),
                ])
            _doctor_print(f"✓ {source} config: " + ", ".join(fields))
        _doctor_print(f"Backend selection: ask={routes.ask}, refresh={routes.refresh}")
        prefix, detail = _check_provider(workspace_path, values, routes, enabled=check_provider)
        _doctor_print(f"{prefix} Provider reachability: {detail}")
    except (OSError, UnicodeError) as exc:
        _doctor_print(f"✗ .env config: unreadable ({type(exc).__name__})")
        blocking = True
    except ValueError as exc:
        _doctor_print(f"✗ Engine config: {_redact_cli_error(str(exc))}")
        blocking = True

    try:
        knowledge_prefix, knowledge_detail = _knowledge_health(workspace_path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        knowledge_prefix, knowledge_detail = "⚠", f"validation failed ({type(exc).__name__})"
    _doctor_print(f"{knowledge_prefix} Knowledge base health: {knowledge_detail}")

    blocking = _doctor_living(workspace_path, engine_ok) or blocking
    _doctor_print(f"✓ Log location: rb-mcp diagnostic log: {_mcp_log_path()}")

    raise typer.Exit(code=1 if blocking else 0)


@app.command("report", cls=_Command)
def report_cmd(
    message: str = typer.Argument(..., help="Report message to log."),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
) -> None:
    """Log a report to .repobrain/memory/reports.md (no LLM needed)."""
    workspace_path = Path(workspace).expanduser().resolve()
    target = append_to_memory(workspace_path, "reports.md", message)
    console.print(f"[green]Logged report to {target.relative_to(workspace_path)}[/green]")


def _import_living_knowledge():
    """Import ``repobrain_engine.hub.living_knowledge`` or raise an actionable error."""
    try:
        from repobrain_engine.hub import living_knowledge

        return living_knowledge
    except ImportError as exc:
        raise RuntimeError(
            f"RepoBrain engine is not installed. Install: {_INSTALL_ENGINE_HINT}"
        ) from exc


def _redact_cli_error(message: str) -> str:
    """Redact credential-like tokens from CLI error messages when the engine is present."""
    try:
        from repobrain_engine.hub._utils import redact_secrets

        return redact_secrets(message)
    except ImportError:
        return message


def _emit_cli_error(message: str, *, json_output: bool, exit_code: int) -> None:
    """Print an actionable CLI error and exit with ``exit_code``."""
    safe = _redact_cli_error(message)
    if json_output:
        typer.echo(json.dumps({"error": safe}, ensure_ascii=False), err=True)
    else:
        console.print(Text.assemble(("Error: ", "red"), safe), soft_wrap=True)
    raise typer.Exit(code=exit_code)


def _split_csv_options(values: list[str] | None) -> list[str]:
    """Expand repeatable and comma-separated CLI option values."""
    items: list[str] = []
    for raw in values or []:
        for part in raw.split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _mistake_matcher(draft: dict) -> str:
    return f"{draft['candidate_matcher']}: {draft['candidate_forbidden_call'] or draft['candidate_forbidden_regex']}"


@app.command("extract-pitfalls", cls=_Command)
def extract_pitfalls_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Git workspace root."),
    since: str | None = typer.Option(None, "--since", help="Git date, e.g. 2026-01-01 or '2 weeks ago'."),
    limit: int = typer.Option(50, "--limit", help="Recent non-merge commits to inspect (1–500)."),
    write_drafts: bool = typer.Option(False, "--write-drafts", help="Save new drafts to .repobrain/pitfall_drafts.jsonl."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview only, even with --write-drafts."),
    json_output: bool = typer.Option(False, "--json", help="Emit structured drafts and diff statistics."),
) -> None:
    """Find concrete mistakes in fixes, reverts and test-backed changes. Preview by default."""
    try:
        from repobrain_engine.hub.pitfall_extraction import extract_pitfalls

        result = extract_pitfalls(workspace, since=since, limit=limit,
                                  write_drafts=write_drafts, dry_run=dry_run)
    except ImportError as exc:
        _emit_cli_error(f"{exc}. Install: {_INSTALL_ENGINE_HINT}", json_output=json_output, exit_code=1)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        typer.echo(f"Scanned {result['scanned']} commits, found {len(result['drafts'])} draft(s)")
        for draft in result["drafts"]:
            typer.echo(draft["prevention_rule"])
            typer.echo(f"  {draft['id']}  " + _mistake_matcher(draft))
        if result["dry_run"]:
            typer.echo("Preview only. Use --write-drafts to save for review.")
        else:
            typer.echo(f"Saved {result['written']} new draft(s) to {result['draft_file']}")


@app.command("log-mistake", cls=_Command)
def log_mistake_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Git workspace root."),
    from_diff: str | None = typer.Option(None, "--from-diff", help="Use staged or working (unstaged) changes."),
    from_commit: str | None = typer.Option(None, "--from-commit", help="Use a commit SHA or HEAD."),
    test_failure: str | None = typer.Option(None, "--test-failure", help="Observed regression or failure summary."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without recording or enforcing."),
    json_output: bool = typer.Option(False, "--json", help="Emit the candidate and capture metadata as JSON."),
) -> None:
    """Save a corrective diff as an advisory draft for replay and approval."""
    try:
        from repobrain_engine.hub.pitfall_extraction import log_mistake

        result = log_mistake(workspace, from_diff=from_diff, from_commit=from_commit,
                             test_failure=test_failure, dry_run=dry_run)
    except ImportError as exc:
        _emit_cli_error(f"{exc}. Install: {_INSTALL_ENGINE_HINT}", json_output=json_output, exit_code=1)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        typer.echo(result["prevention_rule"])
        typer.echo("Candidate " + _mistake_matcher(result["draft"]))
        typer.echo(f"{result['recording']['action']} {result['id']} ({result['enforcement']})")
        if not dry_run and result["status"] == "candidate_draft":
            typer.echo(f"Review with rb replay-candidate --id {result['id']}")


def _read_signal_file(value: str) -> bytes:
    from repobrain_engine.hub.living_knowledge import MAX_SCAN_BYTES

    path = Path(value).expanduser()
    if not path.is_file():
        raise ValueError(f"Expected a regular file: {path}")
    with path.open("rb") as stream:
        data = stream.read(MAX_SCAN_BYTES + 1)
    if not data or len(data) > MAX_SCAN_BYTES:
        raise ValueError(f"Expected a non-empty file within MAX_SCAN_BYTES: {path}")
    return data


@app.command("capture-failures", cls=_Command)
def capture_failures_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    test_output: str | None = typer.Option(None, "--test-output", help="Local test output or JUnit XML file."),
    review_comments: str | None = typer.Option(None, "--review-comments", help="Local review comments JSON file."),
    source_id: str = typer.Option("", "--source-id", help="Stable test run identifier."),
    from_diff: str | None = typer.Option(None, "--from-diff", help="Link a staged or working correction."),
    from_commit: str | None = typer.Option(None, "--from-commit", help="Link a corrective SHA or HEAD."),
    write_drafts: bool = typer.Option(False, "--write-drafts", help="Save advisory drafts for review."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview even with --write-drafts."),
    json_output: bool = typer.Option(False, "--json", help="Emit incidents as JSON."),
) -> None:
    """Preview local failure reports and optionally link a corrective diff."""
    preview = dry_run or not write_drafts
    try:
        from repobrain_engine.hub.failure_signals import ingest_failure_signals

        if not test_output and not review_comments:
            raise ValueError("Supply --test-output or --review-comments.")
        drafts = ingest_failure_signals(
            workspace,
            test_output=_read_signal_file(test_output).decode("utf-8-sig") if test_output else "",
            review_comments=_read_signal_file(review_comments).decode("utf-8-sig") if review_comments else None,
            source_id=source_id, from_diff=from_diff, from_commit=from_commit, dry_run=preview,
        )
    except ImportError as exc:
        _emit_cli_error(f"{exc}. Install: {_INSTALL_ENGINE_HINT}", json_output=json_output, exit_code=1)
    except (RuntimeError, ValueError, TypeError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps({"dry_run": preview, "drafts": drafts}, ensure_ascii=False, indent=2))
    else:
        typer.echo(f"{'Preview' if preview else 'Captured'} {len(drafts)} incident(s)")
        for draft in drafts:
            typer.echo(f"{draft['id']}  {draft['source_kind']}  {draft['enforcement']}")


@app.command("replay-candidate", cls=_Command)
def replay_candidate_cmd(
    incident_id: str = typer.Option(..., "--id", help="Captured corrective diff ID."),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Git workspace root."),
    clean_control: list[str] | None = typer.Option(None, "--clean-control", help="Additional clean file (repeatable)."),
    json_output: bool = typer.Option(False, "--json", help="Emit replay evidence as JSON."),
) -> None:
    """Check original and corrected snapshots and save the replay result without approving."""
    try:
        from repobrain_engine.hub.failure_signals import verify_candidate_replay

        result = verify_candidate_replay(
            workspace, incident_id, clean_controls=[_read_signal_file(path) for path in clean_control or []],
        )
    except ImportError as exc:
        _emit_cli_error(f"{exc}. Install: {_INSTALL_ENGINE_HINT}", json_output=json_output, exit_code=1)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        typer.echo(f"Original hits {result['bad_hits']}, corrected hits {result['good_hits']}, "
                   f"control hits {result['control_hits']}")
        typer.echo("Verified, awaiting approval." if result["verified"] else "Replay failed.")
    if not result["verified"]:
        raise typer.Exit(code=1)


@app.command("approve-candidate", cls=_Command)
def approve_candidate_cmd(
    incident_id: str = typer.Option(..., "--id", help="Verified corrective diff ID."),
    approver: str = typer.Option(..., "--approver", help="Reviewer approving this guardrail."),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Git workspace root."),
    json_output: bool = typer.Option(False, "--json", help="Emit the approved incident as JSON."),
) -> None:
    """Recheck replay evidence and activate a reviewed blocking guardrail."""
    try:
        from repobrain_engine.hub.failure_signals import approve_candidate_rule

        result = approve_candidate_rule(workspace, incident_id, approver=approver)
    except ImportError as exc:
        _emit_cli_error(f"{exc}. Install: {_INSTALL_ENGINE_HINT}", json_output=json_output, exit_code=1)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        typer.echo(f"Blocking guardrail for {result['id']} approved by {result['approver']}")


@app.command("install-hooks", cls=_Command)
def install_hooks_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project root."),
    git: bool = typer.Option(False, "--git", help="Manage the Git pre-commit check."),
    claude: bool = typer.Option(False, "--claude", help="Check after Claude Code edits."),
    codex: bool = typer.Option(False, "--codex", help="Add runner guidance to AGENTS.md."),
    all_hosts: bool = typer.Option(False, "--all", help="Select all three integrations."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing."),
    uninstall: bool = typer.Option(False, "--uninstall", help="Remove selected managed hooks."),
    json_output: bool = typer.Option(False, "--json", help="Emit the plan as JSON."),
) -> None:
    """Install, update or remove project guardrail integrations."""
    try:
        _import_living_knowledge()
        from rb_cli.hooks import install_hooks

        selected = {"git": git, "claude": claude, "codex": codex}
        report = install_hooks(
            Path(workspace).expanduser().resolve(),
            [name for name, enabled in selected.items() if enabled or all_hosts],
            uninstall=uninstall, dry_run=dry_run,
        )
    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
        return
    if dry_run:
        typer.echo("Dry run. No files changed.")
    if report["executable"]:
        typer.echo(f"Runner  {report['executable']}")
    for name, change in report["hooks"].items():
        typer.echo(f"{name}  {change['action']}  {change['path']}")


@app.command("diagnose", cls=_Command)
def diagnose_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    strict: bool = typer.Option(False, "--strict", help="Exit 1 for warnings or errors."),
    json_output: bool = typer.Option(False, "--json", help="Emit the complete health report."),
) -> None:
    """Inspect living knowledge, source anchors and guardrails without writing."""
    try:
        root = Path(workspace).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"Workspace is not a directory: {root}")
        report = _import_living_knowledge().diagnose_living_knowledge(root)
        from rb_cli.hooks import enforcement_readiness

        report["enforcement_readiness"] = enforcement_readiness(root)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_living_diagnosis(report)
        readiness = report["enforcement_readiness"]
        typer.echo("Enforcement readiness  " + ", ".join(
            f"{key}={value}" for key, value in readiness.items() if key != "errors"
        ))
        for host, error in readiness.get("errors", {}).items():
            typer.echo(f"{host}  {error}")
        counts = ", ".join(f"{k}={v}" for k, v in report["anchor_counts"].items())
        typer.echo(f"Anchors  {counts}")
        typer.echo(f"Guardrails checked  {len(report['guardrail_regex_checks'])}")
        for issue in report["anchor_issues"]:
            typer.echo(f"{issue['kind']} {issue['id']}  {issue['detail']}")
    if strict and report["status"] != "ok":
        raise typer.Exit(code=1)


@app.command("rebaseline", cls=_Command)
def rebaseline_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    record_id: str | None = typer.Option(None, "--id", help="Pitfall or decision identifier."),
    all_stale: bool = typer.Option(False, "--all-stale", help="Select every drifted record."),
    kind: str | None = typer.Option(None, "--kind", help="Limit to pitfall or decision."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and preview without writing."),
    json_output: bool = typer.Option(False, "--json", help="Include old and new SHA-256 digests."),
) -> None:
    """Accept reviewed refactors for --id or --all-stale after checking anchor spans."""
    try:
        result = _import_living_knowledge().rebaseline_stale_anchors(
            workspace, record_id=record_id, all_stale=all_stale, kind=kind, dry_run=dry_run,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        action = "Would update" if dry_run else "Updated"
        typer.echo(f"{action} {len(result['changes'])} record(s)")
        for change in result["changes"]:
            for anchor in change["anchors"]:
                typer.echo(f"{change['kind']} {change['id']}  {anchor['detail']}")


@app.command("migrate", cls=_Command)
def migrate_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate and preview without writing."),
    json_output: bool = typer.Option(False, "--json", help="Emit the migration plan as JSON."),
) -> None:
    """Upgrade living knowledge stores with timestamped pre-migration backups."""
    try:
        result = _import_living_knowledge().migrate_living_knowledge(workspace, dry_run=dry_run)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    if not json_output:
        typer.echo("Dry run (no files written)" if dry_run else "Migration complete")
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("log-decision", cls=_Command)
def log_decision_cmd(
    decision: str = typer.Argument(..., help="The decision made."),
    rationale: str = typer.Argument(..., help="Why this decision was made."),
    title: str | None = typer.Option(
        None,
        "--title",
        "-t",
        help="Optional short decision title.",
    ),
    invariant: list[str] | None = typer.Option(
        None,
        "--invariant",
        help="Architectural invariant enforced by this decision (repeatable).",
    ),
    scope: list[str] | None = typer.Option(
        None,
        "--scope",
        help="Affected module, directory, or file scope (repeatable or comma-separated).",
    ),
    anchor: list[str] | None = typer.Option(
        None,
        "--anchor",
        help="Production source anchor as path, path:line, or path:start-end (repeatable). Test files are excluded.",
    ),
    expires_at: str | None = typer.Option(
        None,
        "--expires-at",
        help="Optional expiry date (YYYY-MM-DD) or ISO-8601 UTC datetime.",
    ),
    decision_id: str | None = typer.Option(
        None,
        "--id",
        help="Optional stable decision identifier.",
    ),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview the verified record without writing."),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit the recorded decision and recording metadata as JSON.",
    ),
) -> None:
    """Log a structured architectural decision to .repobrain/decisions.jsonl and decisions/log.md."""
    workspace_path = Path(workspace).expanduser().resolve()
    try:
        lk = _import_living_knowledge()
    except RuntimeError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)

    try:
        result = lk.record_decision(
            workspace_path,
            dry_run=dry_run,
            decision=decision,
            rationale=rationale,
            title=title,
            invariants=list(invariant) if invariant is not None else None,
            scope=_split_csv_options(scope) or None,
            anchors=list(anchor) if anchor is not None else None,
            expires_at=expires_at,
            decision_id=decision_id,
            also_append_log_md=True,
        )
    except lk.LivingKnowledgeError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    except (ValueError, FileNotFoundError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=2)
    except OSError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)

    if dry_run and not json_output:
        typer.echo("Dry run (no files written)")
    if json_output or dry_run:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return

    recording = result["recording"]
    suffix = (
        f" (mirrored to {recording['log_md']})"
        if recording.get("log_md")
        else ""
    )
    console.print(
        Text.assemble(
            (
                (f"Logged decision {result['id']} "
                f"(action: {recording['action']}, status: {result['status']}) "
                f"to {result['source']}{suffix}"),
                "green",
            )
        ),
        soft_wrap=True,
    )


@app.command("log-pitfall", cls=_Command)
def log_pitfall_cmd(
    title: str = typer.Option(..., "--title", "-t", help="Short pitfall title."),
    symptom: str = typer.Option(
        ...,
        "--symptom",
        "-s",
        help="Observable failure mode or bug symptom.",
    ),
    prevention_rule: str = typer.Option(
        ...,
        "--prevention-rule",
        "--rule",
        "-r",
        help="Actionable rule to prevent this pitfall.",
    ),
    root_cause: str = typer.Option(
        "",
        "--root-cause",
        help="Underlying cause of the pitfall.",
    ),
    scope: list[str] | None = typer.Option(
        None,
        "--scope",
        help="Affected module, directory, or file scope (repeatable or comma-separated).",
    ),
    anchor: list[str] | None = typer.Option(
        None,
        "--anchor",
        help="Production source anchor as path, path:line, or path:start-end (repeatable). Test files are excluded.",
    ),
    term: list[str] | None = typer.Option(
        None,
        "--term",
        help="Domain keyword/term for retrieval matching (repeatable or comma-separated).",
    ),
    expires_at: str | None = typer.Option(
        None,
        "--expires-at",
        help="Optional expiry date (YYYY-MM-DD) or ISO-8601 UTC datetime.",
    ),
    pitfall_id: str | None = typer.Option(
        None,
        "--id",
        help="Optional stable pitfall identifier.",
    ),
    forbidden_regex: str | None = typer.Option(
        None,
        "--forbidden-regex",
        help="Optional regex pattern to enforce as an explicit hard guardrail.",
    ),
    scope_glob: list[str] | None = typer.Option(
        None,
        "--scope-glob",
        help="Optional glob scope for the guardrail check (repeatable or comma-separated).",
    ),
    exclude_glob: list[str] | None = typer.Option(
        None,
        "--exclude-glob",
        help="Optional glob pattern excluded from the guardrail check (repeatable or comma-separated).",
    ),
    case_insensitive: bool = typer.Option(
        False,
        "--case-insensitive",
        help="Match forbidden_regex case-insensitively.",
    ),
    guardrail_message: str | None = typer.Option(
        None,
        "--guardrail-message",
        help="Optional custom message shown when the guardrail triggers.",
    ),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview the verified record without writing."),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit the recorded pitfall and recording metadata as JSON.",
    ),
) -> None:
    """Record a recurring pitfall in .repobrain/pitfalls.jsonl (executable recurrences can graduate to guardrails.json)."""
    workspace_path = Path(workspace).expanduser().resolve()
    try:
        lk = _import_living_knowledge()
    except RuntimeError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)

    try:
        result = lk.record_pitfall(
            workspace_path,
            dry_run=dry_run,
            title=title,
            symptom=symptom,
            prevention_rule=prevention_rule,
            root_cause=root_cause,
            scope=_split_csv_options(scope) or None,
            anchors=list(anchor) if anchor is not None else None,
            terms=_split_csv_options(term) or None,
            expires_at=expires_at,
            pitfall_id=pitfall_id,
            forbidden_regex=forbidden_regex,
            scope_glob=_split_csv_options(scope_glob) or None,
            exclude_glob=_split_csv_options(exclude_glob) or None,
            case_sensitive=not case_insensitive,
            guardrail_message=guardrail_message,
        )
    except lk.LivingKnowledgeError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    except (ValueError, FileNotFoundError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=2)
    except OSError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)

    if dry_run and not json_output:
        typer.echo("Dry run (no files written)")
    if json_output or dry_run:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return

    recording = result["recording"]
    console.print(
        Text.assemble(
            (
                (f"Logged pitfall {result['id']} "
                f"(action: {recording['action']}, status: {result['status']}, "
                f"recurrence_count: {result['recurrence_count']}, confidence: {result['confidence']}, "
                f"promotion: {result['promotion_reason']}) "
                f"to {result['source']}"),
                "green",
            )
        ),
        soft_wrap=True,
    )
    for warning in result.get("warnings", []):
        console.print(Text.assemble(("Warning: ", "yellow"), warning), soft_wrap=True)
    guardrail = result.get("guardrail")
    if recording.get("escalated") and guardrail:
        regex = guardrail.get("forbidden_regex")
        scope_summary = ", ".join(guardrail.get("scope_glob") or ["**"])
        if guardrail.get("forbidden_calls"):
            detail = f"ast_call {', '.join(guardrail['forbidden_calls'])}, scope {scope_summary}"
        else:
            detail = f"pattern {regex}, scope {scope_summary}"
        console.print(
            Text.assemble(
                (
                    (f"Graduated to guardrail {guardrail['id']} in "
                    f".repobrain/guardrails.json ({detail})"),
                    "bold yellow",
                )
            ),
            soft_wrap=True,
        )


@app.command("check-guardrails", cls=_Command)
def check_guardrails_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    path: list[str] | None = typer.Option(
        None,
        "--path",
        help="Optional target file or directory inside the workspace to scan (repeatable).",
    ),
    staged: bool = typer.Option(False, "--staged", help="Scan only changed files from the Git index."),
    require_rules: bool = typer.Option(
        False, "--require-rules", "--strict", help="Require executable rules and complete coverage of each rule."
    ),
    run_commands: bool = typer.Option(
        False, "--run-commands", help="Run configured commands in a trusted working tree."
    ),
    include_drifted: bool = typer.Option(
        True,
        "--include-drifted/--no-drifted",
        help="Include guardrails whose source pitfall anchors have drifted.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit the guardrail check report as JSON.",
    ),
) -> None:
    """Check executable guardrails. Violations exit 1. Strict coverage gaps exit 2."""
    workspace_path = Path(workspace).expanduser().resolve()
    try:
        lk = _import_living_knowledge()
    except RuntimeError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)

    try:
        result = lk.check_guardrails(
            workspace_path,
            target_paths=list(path) if path is not None else None,
            include_drifted=include_drifted,
            staged=staged,
            require_rules=require_rules,
            run_commands=run_commands,
        )
    except lk.LivingKnowledgeError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)
    except (ValueError, FileNotFoundError) as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=2)
    except OSError as exc:
        _emit_cli_error(str(exc), json_output=json_output, exit_code=1)

    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
        raise typer.Exit(code=int(result["exit_code"]))

    from repobrain_engine.hub.guardrail_coverage import (
        CoverageSummary,
        RuleCoverageRecord,
        format_coverage_report,
    )

    violations = result["violations"]
    style = "bold green" if result["passed"] else "bold red" if result["exit_code"] else "yellow"
    console.print(
        Text.assemble(
            (
                (f"{result['status']}: {len(violations)} violation(s) across "
                f"{result['checked_files']} file(s) "
                f"({result['checked_guardrails']} guardrail(s))"),
                style,
            )
        ),
        soft_wrap=True,
    )
    coverage = format_coverage_report(
        CoverageSummary(**result["coverage_summary"]),
        [RuleCoverageRecord(**record) for record in result["rule_coverage"]],
    )
    console.print(Text(coverage), soft_wrap=True)
    for violation in violations:
        console.print(
            Text.assemble(
                (f"{violation['file']}:{violation['line']} ", "bold red"),
                (f"[{violation['guardrail_id']}] {violation['title']} ({violation['actual_backend']})", ""),
            ),
            soft_wrap=True,
        )
        if violation.get("snippet"):
            console.print(Text(f"  Snippet: {violation['snippet']}"), soft_wrap=True)
        rule = violation.get("prevention_rule") or violation.get("message") or ""
        if rule:
            console.print(Text(f"  Rule: {rule}"), soft_wrap=True)
    for warning in result["warnings"]:
        console.print(Text.assemble(("Warning: ", "yellow"), warning), soft_wrap=True)

    raise typer.Exit(code=int(result["exit_code"]))


@app.command("clean", cls=_Command)
def clean_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    force: bool = typer.Option(False, "--force", "-f", help="Force clean without prompting."),
) -> None:
    """Clean temporary logs/caches. Persisted .repobrain/memory/ is preserved."""
    workspace_path = Path(workspace).expanduser().resolve()

    if not force and not typer.confirm(
        f"Are you sure you want to clean temporary logs in {workspace_path}?"
    ):
        console.print("[dim]Aborted clean.[/dim]")
        raise typer.Exit()

    cleaned_count = 0
    failed_items: list[tuple[Path, OSError]] = []

    # Directories to clean
    dirs_to_clean = [
        workspace_path / "artifacts" / "logs",
    ]

    for d in dirs_to_clean:
        if d.exists() and d.is_dir():
            for item in d.iterdir():
                if item.name == ".gitkeep":
                    continue
                try:
                    if item.is_file():
                        item.unlink()
                        cleaned_count += 1
                    elif item.is_dir():
                        shutil.rmtree(item)
                        cleaned_count += 1
                except OSError as exc:
                    failed_items.append((item, exc))

    console.print(f"[green]✔ Cleaned {cleaned_count} temporary files/directories.[/green]")
    if failed_items:
        console.print(
            f"[yellow]⚠ Incomplete cleanup: {len(failed_items)} temporary files/directories could not be removed.[/yellow]",
            soft_wrap=True,
        )
        for item, error in failed_items:
            console.print(f"[yellow]  - {item}: {error}[/yellow]", soft_wrap=True)
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()
