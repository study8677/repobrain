"""File transactions, subprocess limits and CLI boundary regressions."""
from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from rb_cli import cli, hooks, host_adapters
from repobrain_engine.config import use_workspace_settings
from repobrain_engine.hub import failure_signals
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_text


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    run_git(["init", "-q", "--template="], cwd=root).check_returncode()
    monkeypatch.setattr(hooks, "_runner", lambda: "/bin/rb")
    return root


@pytest.mark.parametrize("target", ["claude", "codex", "git", "init"])
@pytest.mark.parametrize("edit", ["append", "replace", "create", "identical_replacement"])
def test_changed_files_never_overwritten_by_plans(project, target, edit):
    name = {"claude": ".claude/settings.json", "git": ".git/hooks/pre-commit"}.get(target, "AGENTS.md")
    path = project / name
    original = '{"env":{"FOO":"old"}}' if target == "claude" else "echo original\n"
    if edit != "create":
        atomic_write_text(path, original)
    if target == "init":
        plans = host_adapters.plan_init(cli._get_templates_dir(), project, force=True)
        change = next(change for change in plans if change.path == path)
    else:
        change = hooks._plan(project, target, "/bin/rb", False)
    if edit == "append":
        with path.open("ab") as stream:
            stream.write(b" ")
    else:
        atomic_write_text(path, original if edit == "identical_replacement" else '{"env":{"KEEP":"yes"}}')
    newer = path.read_bytes()
    with pytest.raises(ValueError, match="changed"):
        change.apply()
    assert path.read_bytes() == newer


def test_claude_removal_cannot_drop_new_setting(project):
    hooks.install_hooks(project, ["claude"], uninstall=False, dry_run=False)
    change = hooks._plan(project, "claude", "", True)
    assert change.action == "removed"
    atomic_write_text(change.path, '{"env":{"KEEP":"yes"}}')
    with pytest.raises(ValueError, match="changed"):
        change.apply()
    assert json.loads(change.path.read_bytes())["env"]["KEEP"] == "yes"


@pytest.mark.parametrize("target", ["git", "claude", "init"])
def test_editor_replacement_during_publication_is_restored(project, monkeypatch, target):
    if target == "init":
        path = project / "CLAUDE.md"
        atomic_write_text(path, "user instructions")
        plans = host_adapters.plan_init(cli._get_templates_dir(), project, force=False)
        change = next(plan for plan in plans if plan.path == path)
    else:
        path = project / (".git/hooks/pre-commit" if target == "git" else ".claude/settings.json")
        atomic_write_text(path, "{}")
        change = hooks._plan(project, target, "/bin/rb", False)
    replace = os.replace

    def save_before_move(src, dst):
        if Path(src) == path:
            atomic_write_text(path, "editor contents")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", save_before_move)
    with pytest.raises(ValueError, match="changed"):
        change.apply()
    assert path.read_bytes() == b"editor contents"


def test_concurrent_installs_serialize_planning_and_application(project):
    def install():
        return hooks.install_hooks(project, ["claude", "git"], uninstall=False, dry_run=False)

    with ThreadPoolExecutor(max_workers=3) as workers:
        results = [job.result() for job in [workers.submit(install) for _ in range(3)]]
    for name in ("git", "claude"):
        assert sorted(r["hooks"][name]["action"] for r in results) == ["created", "unchanged", "unchanged"]


def _native_hook(root):
    path = root / ".git/hooks/pre-commit"
    atomic_write_text(path, "#!/usr/bin/python3\nprint('user')\n", mode=0o750)
    return path, path.with_name("pre-commit.repobrain-user")


def test_interrupted_git_backup_is_cleaned_and_install_can_retry(project, monkeypatch):
    path, backup = _native_hook(project)
    original = path.read_bytes()

    def disk_full(*args, **kwargs):
        assert path.samefile(backup)
        raise OSError(errno.ENOSPC, "disk full")

    with monkeypatch.context() as patch:
        patch.setattr(hooks, "atomic_write_text", disk_full)
        with pytest.raises(OSError, match="disk full"):
            hooks.install_hooks(project, ["git"], uninstall=False, dry_run=False)
    assert path.read_bytes() == original and not backup.exists()
    hooks.install_hooks(project, ["git"], uninstall=False, dry_run=False)
    hooks.install_hooks(project, ["git"], uninstall=True, dry_run=False)
    assert path.read_bytes() == original and not backup.exists()


@pytest.mark.parametrize("uninstall", [True, False])
def test_previous_git_interruption_recovered_only_for_same_inode(project, uninstall):
    path, backup = _native_hook(project)
    original = path.read_bytes()
    atomic_write_text(backup, "unrelated")
    with pytest.raises(ValueError, match="safely"):
        hooks.install_hooks(project, ["git"], uninstall=uninstall, dry_run=False)
    assert backup.read_bytes() == b"unrelated" and path.read_bytes() == original
    backup.unlink()
    os.link(path, backup)
    hooks.install_hooks(project, ["git"], uninstall=uninstall, dry_run=False)
    if not uninstall:
        assert backup.read_bytes() == original and hooks._DELEGATE in path.read_text(encoding="utf-8")
        hooks.install_hooks(project, ["git"], uninstall=True, dry_run=False)
    assert not backup.exists() and path.read_bytes() == original


def test_edited_git_backup_is_never_removed_by_uninstall(project):
    path, backup = _native_hook(project)
    hooks.install_hooks(project, ["git"], uninstall=False, dry_run=False)
    change = hooks._plan(project, "git", "", True)
    installed = path.read_bytes()
    atomic_write_text(backup, "new user script")
    with pytest.raises(ValueError, match="changed"):
        change.apply()
    assert path.read_bytes() == installed and backup.read_bytes() == b"new user script"


@pytest.mark.parametrize("target, name", [
    ("claude", ".claude/settings.json"), ("codex", "AGENTS.md"), ("git", ".git/hooks/pre-commit"),
])
def test_generated_hook_limit_uses_encoded_bytes_before_any_writes(project, monkeypatch, target, name):
    path = project / name
    text = "海" * 128
    if target == "claude":
        text = json.dumps({"env": {"TEXT": text}}, ensure_ascii=False)
    atomic_write_text(path, text)
    before = path.read_bytes()
    plan = hooks._plan(project, target, "/bin/rb", False)
    limit = len(plan.content.encode("utf-8"))
    monkeypatch.setattr(host_adapters, "MAX_TEMPLATE_BYTES", limit - 1)
    other = "git" if target != "git" else "claude"
    other_path = project / (".git/hooks/pre-commit" if other == "git" else ".claude/settings.json")
    with pytest.raises(ValueError, match="exceeds"):
        hooks.install_hooks(project, [other, target], uninstall=False, dry_run=False)
    assert not other_path.exists() and path.read_bytes() == before
    monkeypatch.setattr(host_adapters, "MAX_TEMPLATE_BYTES", limit)
    hooks.install_hooks(project, [target], uninstall=False, dry_run=False)
    assert len(path.read_bytes()) == limit
    hooks.install_hooks(project, [target], uninstall=True, dry_run=False)
    if target == "claude":
        assert json.loads(path.read_bytes()) == json.loads(before)
    else:
        assert path.read_bytes() == before


def test_guardrail_stdin_is_closed_and_bad_utf8_is_operational_error(monkeypatch, capsys):
    run = Mock(wraps=subprocess.run)
    monkeypatch.setattr(hooks.subprocess, "run", run)
    child = "import sys; assert sys.stdin.read() == ''; sys.stdout.buffer.write(bytes([255]))"
    assert hooks._run_check([sys.executable, "-c", child]) == 2
    assert run.call_args.kwargs["stdin"] == subprocess.DEVNULL
    assert run.call_args.kwargs["timeout"] > 0
    assert "no valid JSON" in capsys.readouterr().err


def test_guardrail_timeout_kills_and_reaps_child(monkeypatch, capsys):
    children = []
    popen = subprocess.Popen

    def launch(*args, **kwargs):
        children.append(popen(*args, **kwargs))
        return children[-1]

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setenv("RB_GUARDRAIL_TIMEOUT_SECONDS", "0.05")
    assert hooks._run_check([sys.executable, "-c", "import time; time.sleep(30)"]) == 2
    assert children[0].returncode is not None
    assert "timed out" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "oops", "0"])
def test_invalid_guardrail_timeout_fails_before_spawn(monkeypatch, value):
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("RB_GUARDRAIL_TIMEOUT_SECONDS", value)
    assert hooks._run_check(["rb"]) == 2
    run.assert_not_called()


@pytest.mark.parametrize("args", [
    ["init"], ["ask"], ["ask", "hello", "--project"], ["ask", "hello", "-w"],
    ["context", "--task"], ["context", "--repo"], ["refresh", "--project"],
    ["install-hooks", "--git", "--workspace"], ["report", "entry", "--workspace"],
])
@pytest.mark.parametrize("blank", ["", "  \t"])
def test_blank_explicit_cli_values_never_dispatch(tmp_path, monkeypatch, args, blank):
    monkeypatch.chdir(tmp_path)
    backend = Mock()
    for name in ("plan_init", "_run_hub", "append_to_memory"):
        monkeypatch.setattr(cli, name, backend)
    monkeypatch.setattr(hooks, "install_hooks", backend)
    result = CliRunner().invoke(cli.app, [*args, blank])
    assert result.exit_code == 2 and "empty or whitespace-only" in result.output
    backend.assert_not_called()


@pytest.mark.parametrize("args", [
    ["init"], ["ask", "query", "-w"], ["context", "--project"], ["log-decision", "a", "b", "-w"],
])
def test_path_expansion_error_is_one_json_error(args):
    result = CliRunner().invoke(cli.app, [*args, "~rb-unknown-v15/path", "--json"])
    assert result.exit_code == 1 and json.loads(result.output)["error"]


def test_report_file_workspace_and_denied_write_are_formatted(tmp_path, monkeypatch):
    file = tmp_path / "file"
    file.touch()
    result = CliRunner().invoke(cli.app, ["report", "hello", "-w", str(file)])
    assert result.exit_code == 1 and "not a directory" in result.output
    monkeypatch.setattr(cli, "append_to_memory", Mock(side_effect=PermissionError("write denied")))
    result = CliRunner().invoke(cli.app, ["report", "hello", "-w", str(tmp_path)])
    assert result.exit_code == 1 and "write denied" in result.output and "Traceback" not in result.output


@pytest.mark.parametrize("field,value,valid", [
    ("RB_API_CONCURRENCY", "0", False), ("RB_HOST_TIMEOUT_SECONDS", "private-value", False),
    ("RB_REFRESH_SCAN_ONLY", " true ", False), ("RB_MODULE_DOC_TARGET_CHARS", "-1", False),
    ("RB_API_CONCURRENCY", "1", True), ("RB_REFRESH_SCAN_ONLY", "true", True),
])
def test_doctor_uses_engine_settings_offline(tmp_path, monkeypatch, field, value, valid):
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    monkeypatch.setenv(field, value)
    monkeypatch.setenv("OPENAI_API_KEY", "private-key")
    if valid:
        with use_workspace_settings(tmp_path):
            pass
    else:
        with pytest.raises(ValueError), use_workspace_settings(tmp_path):
            pytest.fail("Settings unexpectedly accepted")
    result = CliRunner().invoke(cli.app, ["doctor", "-w", str(tmp_path)])
    assert (result.exit_code == 0) is valid, result.output
    if not valid:
        assert field in result.output
    assert "private-key" not in result.output and "private-value" not in result.output


@pytest.mark.parametrize("json_output", [False, True])
@pytest.mark.parametrize("preview", [False, True])
def test_capture_rejects_incomplete_duplicate_in_all_modes(tmp_path, json_output, preview):
    report = tmp_path / "report.txt"
    text = "FAILED tests/test_round.py::test_round - ValueError: invalid"
    atomic_write_text(report, text)
    row, = failure_signals.ingest_failure_signals(tmp_path, test_output=text, dry_run=False)
    path = tmp_path / ".repobrain" / failure_signals.DRAFTS_FILENAME
    atomic_write_text(path, json.dumps({"id": row["id"]}) + "\n")
    before = path.read_bytes()
    args = ["capture-failures", "-w", str(tmp_path), "--test-output", str(report)]
    if json_output:
        args.append("--json")
    if not preview:
        args.append("--write-drafts")
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 1
    message = json.loads(result.output)["error"] if json_output else result.output
    assert "pitfall_drafts.jsonl:1" in message and "source_kind" in message
    assert path.read_bytes() == before
