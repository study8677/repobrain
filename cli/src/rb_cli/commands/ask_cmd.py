"""Send a repo question to the engine with its built-in pitfall retrieval."""

from __future__ import annotations

from pathlib import Path

import typer

from rb_cli.commands import common


def ask_cmd(
    question: str = typer.Argument(..., help="Question about the project."),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    project: str | None = typer.Option(
        None, "--project", help="Send selected project evidence to the workspace model."
    ),
    repo: list[str] | None = typer.Option(
        None, "--repo", help="Limit project evidence to these members."
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit a machine-readable JSON envelope for programmatic callers.",
    ),
) -> None:
    """Ask a model about the repo with relevant pitfalls as advice."""
    workspace_path = Path(workspace).expanduser().resolve()
    # The engine would read a question such as "--json" as one of its own options.
    literal = question.startswith("-")
    args = ["ask", *([] if literal else [question]), *common.scope_args(project, repo)]
    if json_output:
        args.append("--json")
    if literal:
        args.extend(["--", question])
    code = common.run_hub(workspace_path, *args)
    raise typer.Exit(code=code)
