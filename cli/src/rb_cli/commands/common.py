"""Resolve workspace scope and run the optional RepoBrain engine for CLI commands."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final, NoReturn

import typer

_REPO_ROOT = Path(__file__).resolve().parents[4]
_ENGINE_SCRIPTS = {"ask": "rb-ask", "context": "rb-context", "refresh": "rb-refresh"}
INSTALL_ENGINE_HINT: Final = (
    "pip install ./engine or pip install "
    '"git+https://github.com/study8677/repobrain.git#subdirectory=engine"'
)


def redact_error(message: str) -> str:
    """Use the engine's secret filter when available, including for CLI-only init errors."""
    try:
        from repobrain_engine.hub._utils import redact_secrets
    except ModuleNotFoundError as exc:
        if exc.name == "repobrain_engine":
            return message
        raise
    return redact_secrets(message)


def cli_error(message: str, *, json_output: bool, exit_code: int = 1) -> NoReturn:
    safe = redact_error(message)
    typer.echo(
        json.dumps({"error": safe}, ensure_ascii=False) if json_output else f"✗ {safe}",
        err=True,
    )
    raise typer.Exit(code=exit_code)


class ValidatedCommand(typer.core.TyperCommand):
    """Validate explicit values before path conversion or engine dispatch."""

    def invoke(self, ctx: typer.Context) -> object:
        as_json = bool(ctx.params.get("json_output") or self.name == "context" or ctx.params.get("status"))
        for name, value in ctx.params.items():
            if ctx.get_parameter_source(name).name != "COMMANDLINE":
                continue
            items = value if isinstance(value, (list, tuple)) else [value]
            if any(isinstance(item, str) and not item.strip() for item in items):
                label = name.replace("_", " ").capitalize()
                cli_error(f"{label} cannot be empty or whitespace-only.", json_output=as_json, exit_code=2)
        try:
            return super().invoke(ctx)
        except typer.Exit:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            # Path.expanduser() and symlink loops can also raise RuntimeError.
            cli_error(str(exc), json_output=as_json, exit_code=1)


def run_hub(workspace: Path, command: str, *args: str) -> int:
    """Preserve the engine's output and status, including partial context results."""
    script_name = _ENGINE_SCRIPTS[command]
    engine_args = list(args)
    # Options have to come before "--"; everything after it is a literal argument.
    options_end = engine_args.index("--") if "--" in engine_args else len(engine_args)
    engine_args[options_end:options_end] = ["--workspace", str(workspace)]

    script_path = shutil.which(script_name)
    if not script_path:
        # Hosts can invoke rb by absolute path with its virtualenv absent from PATH.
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

    typer.echo(f"Engine not installed. Install: {INSTALL_ENGINE_HINT}", err=True)
    return 1


def scope_args(project: str | None, repo: list[str] | None) -> list[str]:
    args = (
        ["--project", str(Path(project).expanduser().resolve())]
        if project is not None
        else []
    )
    for alias in repo or []:
        args.extend(["--repo", alias])
    return args


def run_scoped(workspace: list[str] | None, args: list[str]) -> int:
    paths = [Path(value).expanduser().resolve() for value in workspace or ["."]]
    for member in paths[:-1]:
        args.extend(["--workspace", str(member)])
    return run_hub(paths[-1], *args)
