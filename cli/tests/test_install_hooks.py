"""Managed integration lifecycle, including execution with no venv on PATH."""

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import pytest
from rb_cli import cli, hooks
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.living_knowledge import record_pitfall
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text
from typer.testing import CliRunner


def invoke(root, *options, command="install-hooks", code=0):
    result = CliRunner().invoke(cli.app, [command, "-w", str(root), "--json", *options])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.output)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    assert run_git(["init", "-q"], cwd=root).returncode == 0
    # Model the entry point in a venv with spaces and shell metacharacters.
    rb = tmp_path / "Sam's $tools" / "rb"
    atomic_write_text(rb, '#!/bin/sh\necho "$@" >> calls\nexit "${RESULT:-0}"\n', mode=0o700)
    monkeypatch.setattr(sys, "argv", [str(rb)])
    return root, rb


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_preview_install_repeat_and_uninstall_preserve_user_data(project, newline):
    root, rb = project
    git = root / ".git/hooks/pre-commit"
    settings = root / ".claude/settings.json"
    agents = root / "AGENTS.md"
    existing = "#!/usr/bin/env bash\necho user\nexit 0"
    atomic_write_text(git, existing, mode=0o750, newline=newline)
    atomic_write_text(agents, "用户指令\r\nDo not overwrite", newline="")
    group = {"matcher": "Write", "hooks": [{"type": "command", "command": "echo custom"}]}
    user = {"env": {"FOO": "bar"}, "hooks": {"PostToolUse": [group], "PreToolUse": [group]}}
    atomic_write_text(settings, json.dumps(user, indent=2) + "\n", newline=newline)
    paths = [git, agents, settings]

    def snapshot():
        return [(path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode) for path in paths]

    before = snapshot()
    preview = invoke(root, "--all", "--dry-run")
    assert preview["dry_run"] and snapshot() == before
    report = invoke(root, "--all")
    assert report["hooks"] == preview["hooks"]
    assert all(v["action"] == "updated" for v in report["hooks"].values())
    assert report["executable"] == rb.as_posix()
    installed = git.read_bytes()
    assert installed.startswith(f"#!/usr/bin/env bash{newline}# repobrain:guardrails:start\n".encode())
    assert installed.endswith(f"# repobrain:guardrails:end\necho user{newline}exit 0".encode())
    if os.name != "nt":
        assert stat.S_IMODE(git.stat().st_mode) == 0o750
    assert agents.read_bytes().endswith(before[1][0])
    runner = shlex.quote(rb.as_posix())
    assert f"test -x {runner}" in agents.read_text(encoding="utf-8")
    groups = json.loads(settings.read_bytes())["hooks"]["PostToolUse"]
    assert groups[0] == group and len(groups) == 2
    assert f"{runner} check-guardrails" in groups[1]["hooks"][0]["command"]
    after = snapshot()
    assert all(v["action"] == "unchanged" for v in invoke(root, "--all")["hooks"].values())
    invoke(root, "--uninstall", "--all", "--dry-run")
    assert snapshot() == after
    invoke(root, "--uninstall", "--all")
    assert [p.read_bytes() for p in paths] == [row[0] for row in before]
    assert all(
        v["action"] == "unchanged" for v in invoke(root, "--uninstall", "--all")["hooks"].values()
    )


def test_resolve_entry_venv_then_path(project, monkeypatch):
    _, rb = project
    assert hooks.resolve_rb() == rb
    monkeypatch.setattr(sys, "argv", ["rb"])
    monkeypatch.setattr(sys, "executable", str(rb.with_name("python")))
    monkeypatch.setattr(hooks.shutil, "which", lambda _: None)
    if os.name == "nt":
        rb = rb.rename(rb.with_suffix(".exe"))
    assert hooks.resolve_rb() == rb
    monkeypatch.setattr(sys, "executable", str(rb.parent.parent / "python"))
    assert hooks.resolve_rb() is None
    monkeypatch.setattr(hooks.shutil, "which", lambda _: str(rb))
    assert hooks.resolve_rb() == rb


def test_missing_executable_does_not_prevent_removal(project, monkeypatch):
    root, _ = project
    invoke(root, "--all")
    monkeypatch.setattr(hooks, "resolve_rb", lambda: None)
    assert "executable" in invoke(root, "--all", code=1)["error"]
    invoke(root, "--uninstall", "--all")
    for name in (".git/hooks/pre-commit", ".claude/settings.json", "AGENTS.md"):
        assert not (root / name).exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell execution")
def test_git_fails_closed_before_early_user_exit(project, monkeypatch):
    root, rb = project
    hook = root / ".git/hooks/pre-commit"
    atomic_write_text(hook, "#!/bin/sh\necho ran > user\nexit 0\n", mode=0o700)
    monkeypatch.setenv("PATH", os.defpath)
    report = invoke(root, "--git")
    assert report["git_check"] == "staged"
    monkeypatch.setenv("RESULT", "9")
    assert run_git(["hook", "run", "pre-commit"], cwd=root).returncode != 0
    expected = "check-guardrails --staged"
    assert (root / "calls").read_text().splitlines() == [expected]
    assert not (root / "user").exists()
    monkeypatch.setenv("RESULT", "0")
    assert run_git(["hook", "run", "pre-commit"], cwd=root).returncode == 0
    assert (root / "user").exists()
    rb.unlink()
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode == 1 and "executable missing" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell execution")
def test_real_guardrail_blocks_git_and_reports_post_edit_failure(project, monkeypatch):
    root, rb = project
    atomic_write_text(rb, f"#!{sys.executable}\nfrom rb_cli.cli import app\napp()\n", mode=0o700)
    monkeypatch.setenv("PATH", os.defpath)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    record_pitfall(
        root,
        title="Rounding",
        symptom="Incorrect total",
        prevention_rule="Use cents",
        forbidden_regex=r"\bround\(",
        scope_glob=["billing.py"],
    )
    invoke(root, "--all")
    atomic_write_text(root / "billing.py", "round(1.5)\n")
    assert run_git(["add", "billing.py"], cwd=root).returncode == 0
    atomic_write_text(root / "billing.py", "total = 150\n")
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode == 1 and "billing.py:1" in result.stderr
    atomic_write_text(root / "billing.py", "round(1.5)\n")
    settings = json.loads((root / ".claude/settings.json").read_bytes())
    command = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    post = subprocess.run(
        ["/bin/sh", "-c", command],
        cwd=root.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert post.returncode == 2 and "billing.py:1" in post.stderr
    atomic_write_text(root / "billing.py", "total = 150\n")
    assert run_git(["add", "billing.py"], cwd=root).returncode == 0
    assert run_git(["hook", "run", "pre-commit"], cwd=root).returncode == 0


def test_diagnose_and_refresh_moved_runner(project, monkeypatch):
    root, rb = project
    invoke(root, "--all")
    # Windows' default search path omits Git for Windows.
    git = shutil.which("git")
    assert git
    monkeypatch.setenv("PATH", str(Path(git).parent))
    readiness = invoke(root, command="diagnose")["enforcement_readiness"]
    assert not readiness["rb_on_path"]
    for key in ("git_pre_commit_installed", "claude_configured", "codex_configured"):
        assert readiness[key], readiness
    moved = rb.rename(root / "rb")
    monkeypatch.setattr(sys, "argv", [str(moved)])
    assert not invoke(root, command="diagnose")["enforcement_readiness"]["git_pre_commit_installed"]
    report = invoke(root, "--all")
    for change in report["hooks"].values():
        assert change["action"] == "updated"
        text = Path(change["path"]).read_text(encoding="utf-8")
        assert moved.as_posix() in text and "$tools" not in text
        assert text.count("check-guardrails") == 1


def test_diagnose_without_git_reports_only_the_git_error(project, monkeypatch):
    root, _ = project
    invoke(root, "--all")
    monkeypatch.setenv("PATH", str(root / "empty"))
    readiness = invoke(root, command="diagnose")["enforcement_readiness"]
    assert not readiness["git_pre_commit_installed"]
    assert readiness["errors"].keys() == {"git"}
    assert readiness["claude_configured"] and readiness["codex_configured"]


@pytest.mark.parametrize(
    "bad",
    [
        "{",
        "[]",
        '{"hooks":1}',
        '{"hooks":{},"hooks":{}}',
        '{"hooks":{"PostToolUse":{}}}',
        '{"disableAllHooks":true}',
    ],
)
def test_bad_settings_abort_entire_plan(project, bad):
    root, _ = project
    path = root / ".claude/settings.json"
    atomic_write_text(path, bad)
    assert invoke(root, "--all", code=1)["error"]
    assert path.read_text() == bad
    assert not (root / ".git/hooks/pre-commit").exists()
    assert not (root / "AGENTS.md").exists()
    status = invoke(root, command="diagnose")["enforcement_readiness"]
    assert not status["claude_configured"] and status["errors"]["claude"]


def test_ambiguous_marker_and_linked_target_are_untouched(project):
    root, _ = project
    target = root / "AGENTS.md"
    atomic_write_text(target, "<!-- repobrain:guardrails:start -->\nuser")
    assert "Ambiguous" in invoke(root, "--codex", code=1)["error"]
    assert target.read_text().endswith("user")
    link = root / ".git/hooks/pre-commit"
    try:
        link.symlink_to(target)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege required")
        raise
    assert "symlink" in invoke(root, "--git", code=1)["error"]
    assert link.is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shebang execution")
def test_python_hook_runs_after_guard_and_restores_original(project):
    root, _ = project
    hook = root / ".git/hooks/pre-commit"
    original = f"#!{sys.executable}\nfrom pathlib import Path\nPath('ran').touch()\n"
    atomic_write_text(hook, original, mode=0o750)
    preview = invoke(root, "--git", "--dry-run")
    assert preview["hooks"]["git"]["action"] == "updated"
    backup = hook.with_name("pre-commit.repobrain-user")
    assert not backup.exists()
    invoke(root, "--git")
    assert invoke(root, "--git")["hooks"]["git"]["action"] == "unchanged"
    assert run_git(["hook", "run", "pre-commit"], cwd=root).returncode == 0
    assert (root / "ran").exists() and (root / "calls").exists()
    invoke(root, "--git", "--uninstall")
    assert hook.read_text() == original and not backup.exists()
    assert stat.S_IMODE(hook.stat().st_mode) == 0o750


@pytest.mark.skipif(os.name == "nt", reason="POSIX execute bit")
def test_disabled_shell_hook_stays_disabled_and_custom_hooks_path_is_respected(project):
    root, _ = project
    assert run_git(["config", "core.hooksPath", ".githooks"], cwd=root).returncode == 0
    hook = root / ".githooks/pre-commit"
    atomic_write_text(hook, "exit 9\n", mode=0o640)
    invoke(root, "--git")
    assert run_git(["hook", "run", "pre-commit"], cwd=root).returncode == 0
    assert (root / "calls").exists()
    invoke(root, "--git", "--uninstall")
    assert hook.read_text() == "exit 9\n"
    assert stat.S_IMODE(hook.stat().st_mode) == 0o640


def test_non_git_preview_and_target_selection(tmp_path):
    assert "Select" in invoke(tmp_path, code=1)["error"]
    assert invoke(tmp_path, "--git", code=1)["error"]
    assert not (tmp_path / ".git").exists()


def test_context_can_find_venv_sibling_without_path(tmp_path, monkeypatch):
    name = "rb-context.exe" if os.name == "nt" else "rb-context"
    sibling = tmp_path / "bin" / name
    atomic_write_text(sibling, "entry point", mode=0o700)
    monkeypatch.setattr(sys, "executable", str(sibling.with_name("python")))
    monkeypatch.setenv("PATH", str(tmp_path))
    seen = []

    def run(command, *, check):
        seen.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert cli._run_hub(tmp_path, "context", "--task=example") == 0
    assert Path(seen[0][0]).samefile(sibling)


def test_context_uses_windows_pathext_spelling(tmp_path, monkeypatch):
    scripts = tmp_path / "My venv" / "Scripts"
    monkeypatch.setattr(sys, "executable", str(scripts / "python.exe"))
    with (
        patch("shutil.which", side_effect=[None, str(scripts / "rb-context.EXE")]) as which,
        patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run,
    ):
        assert cli._run_hub(tmp_path, "context", "--task=example") == 0
    which.assert_called_with("rb-context", path=str(scripts))
    assert PureWindowsPath(run.call_args.args[0][0]) == PureWindowsPath(scripts / "rb-context.exe")


def test_binary_pre_commit_round_trip_without_decoding(project):
    root, _ = project
    hook = root / ".git/hooks/pre-commit"
    original = b"\x7fELF\0\xff\x01"
    hook.write_bytes(original)
    hook.chmod(0o700)
    invoke(root, "--git")
    assert hook.read_bytes().startswith(b"#!/bin/sh")
    assert hook.with_name("pre-commit.repobrain-user").read_bytes() == original
    invoke(root, "--git", "--uninstall")
    assert hook.read_bytes() == original


def test_user_commands_added_to_managed_claude_group_survive_removal(project):
    root, _ = project
    path = root / ".claude/settings.json"
    invoke(root, "--claude")
    settings = json.loads(path.read_bytes())
    custom = {"type": "command", "command": "echo check-guardrails"}
    settings["hooks"]["PostToolUse"][0]["hooks"].append(custom)
    atomic_write_json(path, settings)
    invoke(root, "--claude", "--uninstall")
    groups = json.loads(path.read_bytes())["hooks"]["PostToolUse"]
    assert groups[0]["hooks"] == [custom]
