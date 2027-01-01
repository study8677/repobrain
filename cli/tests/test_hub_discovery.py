"""Tests for CLI discovery logic for engine-backed commands."""

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from rb_cli.cli import app
from rb_cli.commands import common
from typer.testing import CliRunner

runner = CliRunner()


@pytest.mark.parametrize("command", ["ask", "refresh", "context"])
def test_run_hub_prefers_console_script(tmp_path, command):
    executable = f"/usr/local/bin/rb-{command}"
    with (
        patch("shutil.which", return_value=executable) as which,
        patch("subprocess.run", return_value=MagicMock(returncode=3)) as run,
    ):
        assert common.run_hub(tmp_path, command, "arg") == 3
    which.assert_called_once_with(f"rb-{command}")
    run.assert_called_once_with(
        [executable, "arg", "--workspace", str(tmp_path)], check=False
    )


@pytest.mark.parametrize("command", ["ask", "refresh", "context"])
def test_absolute_rb_finds_sibling_engine_commands(tmp_path, command):
    scripts = Path(sys.executable).parent
    executable = str(scripts / f"rb-{command}")
    with (
        patch("shutil.which", side_effect=[None, executable]) as which,
        patch("subprocess.run", return_value=MagicMock(returncode=0)) as run,
    ):
        assert common.run_hub(tmp_path, command) == 0
    which.assert_called_with(f"rb-{command}", path=str(scripts))
    run.assert_called_once_with([executable, "--workspace", str(tmp_path)], check=False)


def test_run_hub_uses_source_checkout(tmp_path, monkeypatch):
    engine = tmp_path / "engine" / "repobrain_engine"
    engine.mkdir(parents=True)
    (engine / "__main__.py").touch()
    monkeypatch.setattr(common, "_REPO_ROOT", tmp_path)
    with (
        patch("shutil.which", return_value=None),
        patch("subprocess.run", return_value=MagicMock(returncode=0)) as run,
    ):
        assert common.run_hub(tmp_path, "refresh") == 0
    assert run.call_args.args[0][1:4] == ["-m", "repobrain_engine", "refresh"]
    assert run.call_args.kwargs["cwd"] == str(engine.parent)


def test_run_hub_neither_found(tmp_path: Path) -> None:
    """Returns 1 when neither console script nor monorepo dir found."""
    from rb_cli.commands.common import run_hub

    with (
        patch("shutil.which", return_value=None),
        patch("rb_cli.commands.common._REPO_ROOT", tmp_path),
    ):
        code = run_hub(Path("/tmp/project"), "ask", "test")

    assert code == 1


@pytest.mark.parametrize(
    "arguments, expected", [([], ("refresh",)), (["--full"], ("refresh", "--full"))]
)
def test_refresh_command_forwards_only_full(arguments, expected, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        common, "run_hub", lambda workspace, *args: calls.append((workspace, args)) or 0
    )
    result = runner.invoke(app, ["refresh", "--workspace", str(tmp_path), *arguments])
    assert result.exit_code == 0
    assert calls == [(tmp_path.resolve(), expected)]


@pytest.mark.parametrize("old_flag", ["--quick", "--failed-only"])
def test_refresh_command_rejects_removed_flags(old_flag, monkeypatch):
    monkeypatch.setattr(
        common, "run_hub", lambda *args: pytest.fail("Must not run refresh")
    )
    result = runner.invoke(app, ["refresh", old_flag])
    assert result.exit_code == 2


@pytest.mark.parametrize("installed", [True, False], ids=["executable", "module"])
@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    "question",
    ["What does this do?", "flag", "--json", "--example", "--help", "-h", "-1"],
)
def test_ask_passes_the_question_to_the_engine_unchanged(
    question: str, as_json: bool, installed: bool, monkeypatch, capsys, tmp_path: Path
) -> None:
    """An option-shaped question after "--" stays a question in the engine."""
    from repobrain_engine import _cli_entry

    asked = []
    monkeypatch.setattr(
        _cli_entry,
        "_run_ask_pipeline",
        lambda workspace, text: asked.append((workspace, text)) or "answer",
    )
    monkeypatch.setattr(
        _cli_entry, "_emit_ask_json", lambda *args, **kwargs: print("json")
    )
    monkeypatch.setattr(
        common.shutil, "which", lambda name, **kwargs: "/bin/rb-ask" if installed else None
    )
    # Without the executable, run_hub looks for the engine next to the CLI. An
    # installed CLI has none there, so give the test its own checkout.
    checkout = tmp_path / "checkout"
    (checkout / "engine" / "repobrain_engine").mkdir(parents=True)
    (checkout / "engine" / "repobrain_engine" / "__main__.py").touch()
    monkeypatch.setattr(common, "_REPO_ROOT", checkout)

    with patch("subprocess.run", return_value=MagicMock(returncode=3)) as run:
        options = ["--json"] if as_json else []
        result = runner.invoke(
            app, ["ask", "--workspace", str(tmp_path), *options, "--", question]
        )

    assert result.exit_code == 3
    command = run.call_args.args[0]
    if installed:
        assert command[0] == "/bin/rb-ask"
        engine_args = command[1:]
    else:
        assert command[1:4] == ["-m", "repobrain_engine", "ask"]
        assert run.call_args.kwargs["cwd"] == str(checkout / "engine")
        engine_args = command[4:]
    _cli_entry.ask_main(engine_args)
    assert asked == [(tmp_path.resolve(), question)]
    assert capsys.readouterr().out.strip() == ("json" if as_json else "answer")


def test_ask_keeps_project_scope_with_an_option_shaped_question(tmp_path: Path) -> None:
    """Scope options stay in front of the literal question."""

    manifest = tmp_path / "shop.json"
    with patch.object(common, "run_hub", return_value=0) as run:
        result = runner.invoke(
            app, ["ask", "--project", str(manifest), "--repo", "web", "--", "--json"]
        )

    assert result.exit_code == 0
    assert run.call_args.args[1:] == (
        "ask",
        "--project",
        str(manifest.resolve()),
        "--repo",
        "web",
        "--",
        "--json",
    )
