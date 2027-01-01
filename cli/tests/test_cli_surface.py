"""Check the six commands, global version flags and retirement of host checks."""

import subprocess
import sys

import pytest
from rb_cli import __version__, hooks
from rb_cli.cli import app
from rb_cli.host_adapters import OLD_END, OLD_START
from typer.main import get_command
from typer.testing import CliRunner

runner = CliRunner()


def test_public_commands_are_exactly_the_six_core_commands():
    root = get_command(app)
    assert set(root.commands) == {
        "init",
        "refresh",
        "context",
        "ask",
        "pitfall",
        "doctor",
    }
    assert set(root.commands["pitfall"].commands) == {"add", "list", "extract"}
    for args in ([], ["pitfall"]):
        result = runner.invoke(app, [*args, "--help"])
        assert result.exit_code == 0
        assert "advisory" in result.output
        assert "check-guardrails" not in result.output


@pytest.mark.parametrize("flag", ["-V", "--version"])
def test_root_version_matches_package(flag):
    result = runner.invoke(app, [flag])
    assert result.exit_code == 0
    assert result.output.strip() == f"rb v{__version__}"


def test_existing_hook_invocation_is_advisory_even_without_a_runner(tmp_path):
    before = set(tmp_path.iterdir())
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            hooks.__file__,
            "missing-runner",
            "check-guardrails",
            "--staged",
        ],
        cwd=tmp_path,
        capture_output=True,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert result.returncode == 0
    assert "retired" in result.stderr
    assert set(tmp_path.iterdir()) == before


def test_init_updates_old_codex_instructions_without_installing_hooks(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    agents = tmp_path / "AGENTS.md"
    custom = b"My project notes\r\n"
    old = OLD_START + b"\nOld commands\n" + OLD_END + b"\n" + custom
    agents.write_bytes(old)
    assert runner.invoke(app, ["init", "--dry-run"]).exit_code == 0
    assert agents.read_bytes() == old

    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    content = agents.read_bytes()
    assert content.startswith(custom)
    assert OLD_START not in content and b"Old commands" not in content
    assert b"rb pitfall add" in content
    assert (tmp_path / ".repobrain").is_dir()
    assert not (tmp_path / ".git").exists()
    assert not (tmp_path / ".claude").exists()
