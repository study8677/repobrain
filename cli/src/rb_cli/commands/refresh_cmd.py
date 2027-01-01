"""Scan, update or inspect knowledge in the selected workspaces."""

from __future__ import annotations

import typer

from rb_cli.commands import common


def refresh_cmd(
    workspace: list[str] | None = typer.Option(
        None, "--workspace", "-w", help="Repeat for independent Git roots."
    ),
    project: str | None = typer.Option(
        None, "--project", help="Trusted project manifest."
    ),
    repo: list[str] | None = typer.Option(
        None, "--repo", help="Project member to refresh (repeatable)."
    ),
    status: bool = typer.Option(
        False,
        "--status",
        help="Report Git and knowledge versions without refreshing. This cannot be combined with --full, --scan-only, --facts, or --jobs.",
    ),
    scan_only: bool = typer.Option(
        False,
        "--scan-only",
        help="Build static indexes without invoking a model. This cannot be combined with --facts or --status.",
    ),
    facts: bool = typer.Option(
        False,
        "--facts",
        help="Build source-linked AI knowledge using a configured model. This cannot be combined with --scan-only or --status.",
    ),
    jobs: int | None = typer.Option(
        None,
        "--jobs",
        help="Concurrent project refreshes (default: 2). This cannot be combined with --status.",
    ),
    full: bool = typer.Option(
        False,
        "--full",
        help="Force a new complete rebuild instead of automatic updating.",
    ),
) -> None:
    """Scan the repo and update knowledge in .repobrain/."""
    args: list[str] = ["refresh", *common.scope_args(project, repo)]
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
    code = common.run_scoped(workspace, args)
    raise typer.Exit(code=code)
