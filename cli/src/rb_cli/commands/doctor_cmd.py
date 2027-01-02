"""Diagnose RepoBrain installations and optionally remove temporary logs."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path

import typer

from rb_cli import host_adapters
from rb_cli.commands.common import INSTALL_ENGINE_HINT, redact_error
from rb_cli.commands.doctor_knowledge import _knowledge_health
from rb_cli.doctor_provider import check_provider as probe_provider
from rb_cli.doctor_provider import (
    configuration_source,
    load_workspace_env,
    provider_routes,
    validate_engine_settings,
)

_CONFIG_HINT = (
    "configure .env (see INSTALL.md), or run /repobrain:rb-setup (Claude Code) "
    "or /rb-setup (Codex CLI)"
)


# The report marks every line with one of these.
_STATUS_MARKS = "✓✗⚠"


def _prepare_report_output() -> None:
    """Let the report finish when stdout or stderr cannot encode its marks.

    Windows gives redirected or piped output the ANSI code page (often cp1252),
    which has none of them, so the report stopped at its first line. Without an
    encoding chosen through PYTHONIOENCODING, write UTF-8. With one, keep that
    encoding and print "?" for the marks it cannot encode.
    """
    chosen = os.environ.get("PYTHONIOENCODING", "").partition(":")[0].strip()
    for stream in (sys.stdout, sys.stderr):
        try:
            _STATUS_MARKS.encode(getattr(stream, "encoding", None) or "ascii")
        except (UnicodeEncodeError, LookupError):
            if not hasattr(stream, "reconfigure"):
                continue
            if chosen:
                stream.reconfigure(errors="replace")
            else:
                stream.reconfigure(encoding="utf-8")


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
    return False, f"not found; install: {INSTALL_ENGINE_HINT}"


def _check_stores(workspace: Path) -> bool:
    """Report template drift and data integrity errors without evaluating rules."""
    templates = host_adapters.templates_dir()
    problems = host_adapters.check_host_adapters(templates)
    if problems:
        typer.echo(f"✗ Bundled host adapters: {problems}")
    else:
        issues = host_adapters.check_host_adapters(workspace, canonical_dir=templates)
        if issues:
            detail = ", ".join(f"{name} ({issue})" for name, issue in issues.items())
            typer.echo(f"⚠ Host adapters: {detail}. Run rb init to synchronize.")
        else:
            typer.echo("✓ Host adapters: managed commands are consistent")
    if find_spec("repobrain_engine") is None:
        typer.echo("⚠ Living knowledge: engine module unavailable")
        return bool(problems)
    try:
        from repobrain_engine.hub.living_knowledge import diagnose_living_knowledge

        report = diagnose_living_knowledge(workspace)
    except (ImportError, RuntimeError, OSError, ValueError) as exc:
        typer.echo(f"✗ Living knowledge: {redact_error(str(exc))}")
        return True
    status = report["status"]
    prefix = {"ok": "✓", "warning": "⚠", "error": "✗"}[status]
    typer.echo(
        f"{prefix} Living knowledge: {status}, schema v{report['schema_version']}"
    )
    for name, info in report["files"].items():
        if info.get("migration_needed"):
            typer.echo(f"⚠ {name}: older schema")
        if info.get("errors_truncated"):
            typer.echo(f"⚠ {name}: diagnostic error limit reached")
        for error in info["errors"]:
            typer.echo(f"✗ {name}: {error['message']}")
    if report["store_present"]:
        counts = ", ".join(
            f"{key}={value}" for key, value in report["freshness"].items()
        )
        typer.echo(f"Freshness: {counts}")
        for pair in report["near_duplicates"]:
            typer.echo(f"⚠ Near duplicates: {', '.join(pair['ids'])}")
        for issue in report["anchor_issues"]:
            typer.echo(f"⚠ {issue['id']}: {issue['detail']}")
    return bool(problems) or status == "error"


def _clean_logs(workspace: Path, *, force: bool) -> bool:
    """Limit removal to artifacts/logs. Return whether cleanup failed."""
    logs = workspace / "artifacts" / "logs"
    for path in (logs.parent, logs):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            typer.echo(f"✗ Refusing to clean through a link at {path}")
            return True
    try:
        entries = [item for item in logs.iterdir() if item.name != ".gitkeep"]
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        typer.echo(f"✗ Cannot list logs: {redact_error(str(exc))}")
        return True
    if entries and not force and not typer.confirm(f"Delete temporary logs in {logs}?"):
        typer.echo("Aborted clean.")
        return False

    failures = []
    for item in entries:
        try:
            if not item.is_symlink() and item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        except OSError as exc:
            failures.append(redact_error(f"{item}: {exc}"))

    typer.echo(f"Cleaned {len(entries) - len(failures)} temporary files/directories.")
    if failures:
        typer.echo(f"⚠ Incomplete cleanup: {len(failures)} items could not be removed.")
        for error in failures:
            typer.echo(f"  - {error}")
    return bool(failures)


def doctor_cmd(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    check_provider: bool = typer.Option(
        False,
        "--check-provider",
        help="Probe the configured ask provider. Default is offline.",
    ),
    clean: bool = typer.Option(
        False, "--clean", help="Remove temporary files in artifacts/logs/."
    ),
    force: bool = typer.Option(
        False, "--force", "-f", help="Skip confirmation for --clean."
    ),
) -> None:
    """Check installation, provider configuration and local knowledge."""
    if force and not clean:
        raise typer.BadParameter("--force requires --clean.")
    _prepare_report_output()
    workspace_path = Path(workspace).expanduser().resolve()
    if not workspace_path.is_dir():
        raise ValueError(f"Workspace is not a directory: {workspace_path}")
    engine_ok, engine_detail = _engine_is_available()
    typer.echo(f"{'✓' if engine_ok else '✗'} Engine install: {engine_detail}")
    failed = not engine_ok

    try:
        env_exists, values, user_applied = load_workspace_env(workspace_path)
        if find_spec("repobrain_engine") is not None:
            validate_engine_settings(workspace_path)
        else:
            typer.echo("⚠ Engine module unavailable. Only provider fields can be checked.")
        routes = provider_routes(values)
        source = configuration_source(env_exists, values, user_applied)
        if routes.problem:
            typer.echo(f"✗ {source} config: {routes.problem}; {_CONFIG_HINT}")
            failed = True
        elif routes.ask == "unconfigured":
            reason = (
                ".env missing"
                if not env_exists
                else "missing API or host configuration"
            )
            typer.echo(f"✗ .env config: {reason}; {_CONFIG_HINT}")
            failed = True
        else:
            fields = []
            if routes.ask in {"codex", "generic"}:
                fields.append(f"RB_HOST_RUNNER={routes.ask}")
            if "api" in {routes.ask, routes.refresh}:
                fields.extend(
                    [
                        "OPENAI_BASE_URL="
                        + (
                            "configured" if values.get("OPENAI_BASE_URL") else "default"
                        ),
                        "OPENAI_API_KEY="
                        + ("configured" if values.get("OPENAI_API_KEY") else "absent"),
                        "OPENAI_MODEL="
                        + ("configured" if values.get("OPENAI_MODEL") else "default"),
                    ]
                )
            typer.echo(f"✓ {source} config: " + ", ".join(fields))
        typer.echo(f"Backend selection: ask={routes.ask}, refresh={routes.refresh}")
        prefix, detail = probe_provider(
            workspace_path, values, routes, enabled=check_provider
        )
        typer.echo(f"{prefix} Provider reachability: {detail}")
    except (OSError, UnicodeError) as exc:
        typer.echo(f"✗ .env config: unreadable ({type(exc).__name__})")
        failed = True
    except ValueError as exc:
        typer.echo(f"✗ Engine config: {redact_error(str(exc))}")
        failed = True

    try:
        knowledge_prefix, knowledge_detail = _knowledge_health(workspace_path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        knowledge_prefix, knowledge_detail = (
            "⚠",
            f"validation failed ({type(exc).__name__})",
        )
    typer.echo(f"{knowledge_prefix} Knowledge base health: {knowledge_detail}")

    failed = _check_stores(workspace_path) or failed
    typer.echo(f"✓ Log location: rb-mcp diagnostic log: {_mcp_log_path()}")

    if clean:
        failed = _clean_logs(workspace_path, force=force) or failed
    if failed:
        raise typer.Exit(code=1)
