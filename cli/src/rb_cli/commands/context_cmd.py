"""Request compact local evidence and relevant pitfall reminders from the engine."""

from __future__ import annotations

import typer

from rb_cli.commands import common


def context_cmd(
    question: str | None = typer.Argument(
        None,
        help="Task to look up locally.",
    ),
    workspace: list[str] | None = typer.Option(
        None, "--workspace", "-w", help="Repeat for independent Git roots."
    ),
    project: str | None = typer.Option(
        None, "--project", help="Trusted project manifest."
    ),
    repo: list[str] | None = typer.Option(
        None, "--repo", help="Project member to search (repeatable)."
    ),
    task: str | None = typer.Option(
        None,
        "--task",
        help="Task to use in place of the positional question.",
    ),
    anchor: list[str] | None = typer.Option(
        None, "--anchor", help="Literal symbol, route, event or error (repeatable)."
    ),
    file: list[str] | None = typer.Option(
        None, "--file", help="Seed file, repo:path for a project (repeatable)."
    ),
    expand: list[str] | None = typer.Option(
        None, "--expand", help="Expand a current evidence ref (repeatable)."
    ),
    budget: int = typer.Option(
        6000, "--budget", help="Total JSON character budget (512–100000)."
    ),
    impact: bool = typer.Option(
        False, "--impact", help="Trace potential contract consumers."
    ),
    schema: str | None = typer.Option(
        None,
        "--schema",
        help="Choose context.v1 or context.v2.",
    ),
    cursor: str | None = typer.Option(
        None, "--cursor", help="Resume with the original task and scope."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="JSON is the default format."
    ),
) -> None:
    """Get compact local evidence and relevant pitfalls without a model.

    Positional questions default to context.v2 and --task defaults to context.v1.
    An explicit --schema overrides either.
    """
    args = ["context", *common.scope_args(project, repo), "--budget", str(budget)]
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
    raise typer.Exit(code=common.run_scoped(workspace, args))
