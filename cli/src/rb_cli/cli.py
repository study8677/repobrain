"""Register the six public rb commands and the root version option."""

import typer

from rb_cli import __version__
from rb_cli.commands.ask_cmd import ask_cmd
from rb_cli.commands.common import ValidatedCommand
from rb_cli.commands.context_cmd import context_cmd
from rb_cli.commands.doctor_cmd import doctor_cmd
from rb_cli.commands.init_cmd import init_cmd
from rb_cli.commands.pitfall_cmd import app as pitfall_app
from rb_cli.commands.refresh_cmd import refresh_cmd

app = typer.Typer(
    name="rb",
    help="RepoBrain · Find code, ask questions and remember pitfalls.",
    add_completion=False,
    no_args_is_help=True,
)


@app.callback(invoke_without_command=True)
def main(
    version: bool = typer.Option(
        False, "--version", "-V", is_eager=True, help="Show the CLI version."
    ),
) -> None:
    if version:
        typer.echo(f"rb v{__version__}")
        raise typer.Exit()


app.command("init", cls=ValidatedCommand)(init_cmd)
app.command("refresh", cls=ValidatedCommand)(refresh_cmd)
app.command("context", cls=ValidatedCommand)(context_cmd)
app.command("ask", cls=ValidatedCommand)(ask_cmd)
app.add_typer(pitfall_app, name="pitfall")
app.command("doctor", cls=ValidatedCommand)(doctor_cmd)


if __name__ == "__main__":
    app()
