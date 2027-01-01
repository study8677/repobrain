"""Initialize a project and preview or apply its managed AI instructions."""

from __future__ import annotations

import json
import os
import re
import shlex
from contextlib import nullcontext
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.text import Text
from rich.tree import Tree

from rb_cli import host_adapters
from rb_cli.commands.common import cli_error

console = Console()


def _shell_quote(path: Path) -> str:
    """Quote a path for a printed command, leaving ordinary paths unchanged."""
    if os.name == "nt":
        # list2cmdline would leave cmd.exe metacharacters such as & unquoted.
        text = str(path)
        return text if re.fullmatch(r"[\w\\/:.~-]+", text) else f'"{text}"'
    return shlex.quote(str(path))


def init_cmd(
    target_dir: str = typer.Argument(
        ".",
        help="Directory to inject RepoBrain context into.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite unmanaged templates. Host customizations outside managed blocks are preserved.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview file changes without writing."
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="List template actions as JSON.",
    ),
) -> None:
    """Initialize .repobrain/ and AI templates in the current or given directory."""
    target = Path(target_dir).expanduser()
    if target.is_symlink():
        cli_error(f"Refusing symlink at {target}", json_output=json_output)
    target = target.resolve()
    if target.exists() and not target.is_dir():
        cli_error(f"Target is not a directory: {target}", json_output=json_output)

    templates = host_adapters.templates_dir()
    if not templates.is_dir():
        cli_error(
            "Templates directory not found. Check the CLI installation.",
            json_output=json_output,
        )
    with nullcontext() if dry_run else host_adapters.install_lock(target):
        changes = host_adapters.plan_init(templates, target, force=force)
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

    tree = Tree(Text(f"{target.name}/", style="bold green"))
    for path_str, action in actions.items():
        if action != "unchanged" and not path_str.startswith("artifacts/"):
            tree.add(Text(f"{action} {path_str}", style="dim"))
    artifacts_node = tree.add("[bold green]artifacts/[/bold green]")
    artifacts_node.add("[dim]logs/[/dim]")

    console.print()
    if not force:
        console.print(
            "[dim]Custom text is preserved. Use --force to reset unmanaged templates.[/dim]"
        )
    console.print(tree)
    console.print()

    next_steps = Text.assemble(
        ("Next steps:\n\n", "bold"),
        ("  1. ", "bold cyan"),
        ("cd ", ""),
        (_shell_quote(target), "bold"),
        ("\n", ""),
        ("  2. ", "bold cyan"),
        ("Open the directory in your AI editor.\n", ""),
        ("  3. ", "bold cyan"),
        ('Run rb context "your task" for local evidence and pitfalls.\n', ""),
    )

    console.print(
        Panel(
            next_steps,
            title="[bold green]✔ RepoBrain initialized[/bold green]",
            border_style="green",
            padding=(1, 2),
        ),
    )
