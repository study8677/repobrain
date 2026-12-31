"""Managed integration lifecycle, including execution with no venv on PATH."""

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

import pytest
from rb_cli import cli, hooks
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.guardrail_coverage import (
    RuleCoverageRecord,
    summarize_coverage,
)
from repobrain_engine.hub.living_knowledge import record_pitfall
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text
from typer.testing import CliRunner

_CLEAN = {
    "status": "PASS", "passed": True, "exit_code": 0,
    "checked_guardrails": 1, "checked_files": 1, "violations": [], "warnings": [],
}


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
    record = RuleCoverageRecord("working", "regex", {"regex"}, 1, 1)
    clean = {**_CLEAN, "coverage_summary": asdict(summarize_coverage([record]))}
    atomic_write_text(
        rb,
        '#!/bin/sh\necho "$@" >> calls\n'
        f"echo '{json.dumps(clean)}'\n"
        'exit "${RESULT:-0}"\n',
        mode=0o700, newline="",
    )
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
    assert installed.startswith(b"#!/usr/bin/env bash\n# repobrain:guardrails:start\n")
    assert installed.endswith(b"# repobrain:guardrails:end\necho user\nexit 0")
    assert b"\r" not in installed
    if os.name != "nt":
        assert stat.S_IMODE(git.stat().st_mode) == 0o750
    assert agents.read_bytes().endswith(before[1][0])
    runner = shlex.quote(rb.as_posix())
    assert f"test -x {runner}" in agents.read_text(encoding="utf-8")
    groups = json.loads(settings.read_bytes())["hooks"]["PostToolUse"]
    assert groups[0] == group and len(groups) == 2
    assert f"{runner} check-guardrails --staged --require-rules --json" in git.read_text(encoding="utf-8")
    assert f"{runner} check-guardrails --require-rules --json" in agents.read_text(encoding="utf-8")
    command = groups[1]["hooks"][0]["command"]
    assert f'{runner} check-guardrails --workspace "${{CLAUDE_PROJECT_DIR:?}}" --require-rules --json' in command
    assert command.endswith("|| exit 2 # repobrain:guardrails")
    assert settings.read_bytes().endswith(newline.encode())
    after = snapshot()
    assert all(v["action"] == "unchanged" for v in invoke(root, "--all")["hooks"].values())
    invoke(root, "--uninstall", "--all", "--dry-run")
    assert snapshot() == after
    invoke(root, "--uninstall", "--all")
    assert [p.read_bytes() for p in paths] == [row[0] for row in before]
    assert all(
        v["action"] == "unchanged" for v in invoke(root, "--uninstall", "--all")["hooks"].values()
    )


@pytest.mark.parametrize("original", ["", "Keep existing instructions.\r\n"], ids=["remove", "rewrite"])
@pytest.mark.parametrize("edit", ["replace", "append"])
def test_codex_uninstall_rejects_concurrent_edits(project, monkeypatch, original, edit):
    root, _ = project
    path = root / "AGENTS.md"
    if original:
        atomic_write_text(path, original, newline="")
    invoke(root, "--codex")
    installed = path.read_bytes()
    addition = b"\nRun the billing tests.\n"
    apply = hooks._Change.apply

    def edit_before_apply(change):
        if edit == "replace":
            atomic_write_text(path, (installed + addition).decode(), newline="")
        else:
            with path.open("ab") as stream:
                stream.write(addition)
        apply(change)

    with monkeypatch.context() as patcher:
        patcher.setattr(hooks._Change, "apply", edit_before_apply)
        error = invoke(root, "--codex", "--uninstall", code=1)["error"]
    assert "AGENTS.md" in error and "changed" in error
    assert path.read_bytes() == installed + addition
    invoke(root, "--codex", "--uninstall")
    assert path.read_bytes() == original.encode() + addition


@pytest.mark.parametrize("when", ["before", "after"])
def test_codex_uninstall_preserves_edits_during_replacement(project, monkeypatch, when):
    root, _ = project
    path = root / "AGENTS.md"
    atomic_write_text(path, "Keep these instructions.\n")
    invoke(root, "--codex")
    installed = path.read_bytes()
    replace = os.replace

    def edit_during_move(src, dst):
        if Path(src) == path and when == "before":
            atomic_write_text(path, "Run the billing tests.\n")
        replace(src, dst)
        if Path(src) == path and when == "after":
            atomic_write_text(path, "Run the billing tests.\n")

    monkeypatch.setattr(os, "replace", edit_during_move)
    error = invoke(root, "--codex", "--uninstall", code=1)["error"]
    assert "AGENTS.md" in error and "changed" in error
    assert path.read_text(encoding="utf-8") == "Run the billing tests.\n"
    if when == "after":
        backup, = root.glob(".rb-codex-*/AGENTS.md")
        assert str(backup) in error and backup.read_bytes() == installed


def test_concurrent_codex_uninstalls_remove_the_block_once(project):
    root, _ = project
    path = root / "AGENTS.md"
    atomic_write_text(path, "Run the billing tests.\n", newline="")
    invoke(root, "--codex")

    def uninstall():
        result = hooks.install_hooks(root, ["codex"], uninstall=True, dry_run=False)
        return result["hooks"]["codex"]["action"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(uninstall) for _ in range(4)]
    assert sorted(job.result() for job in jobs) == ["unchanged"] * 3 + ["updated"]
    assert path.read_bytes() == b"Run the billing tests.\n"
    assert not list(root.glob(".rb-codex-*"))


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
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_git_fails_closed_before_early_user_exit(project, monkeypatch, newline):
    root, rb = project
    hook = root / ".git/hooks/pre-commit"
    atomic_write_text(hook, "#!/bin/sh\necho ran > user\nexit 0\n", mode=0o700, newline=newline)
    before = hook.read_bytes()
    monkeypatch.setenv("PATH", os.defpath)
    report = invoke(root, "--git")
    assert report["git_check"] == "staged"
    monkeypatch.setenv("RESULT", "9")
    assert run_git(["hook", "run", "pre-commit"], cwd=root).returncode != 0
    expected = "check-guardrails --staged --require-rules --json"
    assert (root / "calls").read_text().splitlines() == [expected]
    assert not (root / "user").exists()
    monkeypatch.setenv("RESULT", "0")
    assert run_git(["hook", "run", "pre-commit"], cwd=root).returncode == 0
    assert (root / "user").exists()
    rb.unlink()
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode == 1 and "executable missing" in result.stderr
    invoke(root, "--git", "--uninstall")
    assert hook.read_bytes() == before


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


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell and shebang execution")
def test_six_non_python_files_block_all_hosts_even_without_rb_on_path(project, monkeypatch):
    root, rb = project
    atomic_write_text(rb, f"#!{sys.executable}\nfrom rb_cli.cli import app\napp()\n", mode=0o700)
    monkeypatch.setenv("PATH", os.defpath)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))
    invoke(root, "--all")
    for suffix in ("js", "tsx", "go", "rs", "java", "rb"):
        atomic_write_text(root / f"app.{suffix}", "round(value)\n")
    assert run_git(["add", "--", "app.*"], cwd=root).returncode == 0
    rules = [{"id": "no-round", "matcher": "ast_call", "forbidden_calls": ["round"]}]
    path = root / ".repobrain/guardrails.json"
    atomic_write_json(path, {"schema_version": 2, "guardrails": rules})

    settings = json.loads((root / ".claude/settings.json").read_bytes())
    claude = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    codex = next(line for line in (root / "AGENTS.md").read_text().splitlines() if "check-guardrails" in line)
    results = [run_git(["hook", "run", "pre-commit"], cwd=root)]
    for command in (claude, codex):
        results.append(subprocess.run(
            ["/bin/sh", "-c", command], cwd=root, text=True, encoding="utf-8",
            errors="replace", capture_output=True, check=False,
        ))
    for result in results:
        assert result.returncode != 0
        for suffix in ("js", "tsx", "go", "rs", "java", "rb"):
            assert f"app.{suffix}:1 [no-round]" in result.stderr
        assert result.stderr.count("(universal_lexer)") == 6
        assert "PASS" not in result.stdout + result.stderr

    # A clean second rule cannot hide the six violations.
    rules.append({"id": "working", "forbidden_regex": "disallowed"})
    atomic_write_json(path, {"schema_version": 2, "guardrails": rules})
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode != 0 and result.stderr.count("[no-round]") == 6
    assert "PASS" not in result.stderr

    # Both rules actually run on the staged clean files.
    for suffix in ("js", "tsx", "go", "rs", "java", "rb"):
        atomic_write_text(root / f"app.{suffix}", 'safe("round(value)")\n')
    assert run_git(["add", "--", "app.*"], cwd=root).returncode == 0
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode == 0, result.stderr
    rules[0]["scope_glob"] = ["*.py"]
    atomic_write_json(path, {"schema_version": 2, "guardrails": rules})
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode != 0 and "no-round (uncovered_zero_files)" in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="POSIX shebang execution")
def test_real_git_hook_requires_rules_and_does_not_run_commands(project):
    root, rb = project
    atomic_write_text(rb, f"#!{sys.executable}\nfrom rb_cli.cli import app\napp()\n", mode=0o700)
    invoke(root, "--git")
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode != 0 and "no_executable_guardrails" in result.stderr
    atomic_write_json(root / ".repobrain/guardrails.json", {
        "schema_version": 2,
        "guardrails": [
            {"id": "working", "forbidden_regex": "disallowed"},
            {"id": "external", "matcher": "command", "command": "touch ran"},
        ],
    })
    atomic_write_text(root / "app.py", "safe()\n")
    assert run_git(["add", "app.py"], cwd=root).returncode == 0
    result = run_git(["hook", "run", "pre-commit"], cwd=root)
    assert result.returncode != 0 and "command skipped" in result.stderr
    assert not (root / "ran").exists()


@pytest.mark.parametrize("changes,diagnostic", [
    ({}, "Cannot verify complete per-rule coverage"),
    ({"checked_files": 0}, "Zero guardrail coverage"),
    ({"status": "coverage_gap", "passed": False, "exit_code": 2,
      "warnings": ["no-round: unsupported_matcher, backend missing"]}, "backend missing"),
    ({"status": "uncovered_zero_files", "passed": False}, "uncovered_zero_files"),
    ({"warnings": ["skipped big.js: too large"]}, "skipped big.js"),
    ({"status": "passed", "coverage_summary": {"has_coverage_gaps": True}}, "per-rule coverage"),
])
def test_hook_refuses_incomplete_results_even_on_process_success(changes, diagnostic, capsys):
    payload = json.dumps({**_CLEAN, **changes}) + "\r\n"
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=payload)):
        assert hooks._run_check(["rb", "check-guardrails", "--require-rules", "--json"]) == 2
    assert diagnostic in capsys.readouterr().err


def run_passing_process(report):
    proc = subprocess.CompletedProcess([], 0, stdout=json.dumps(report))
    with patch("subprocess.run", return_value=proc):
        return hooks._run_check(["rb", "check-guardrails", "--require-rules", "--json"])


@pytest.mark.parametrize("changes", [
    {"actual_backends_used": [], "evaluated_files_count": 0, "skipped_files_count": 1,
     "skip_reasons": ["ok.py: read failed"], "status": "uncovered_zero_files"},
    {"skipped_files_count": 1},
    {"status": "partial_coverage"},
    {"status": "unsupported_matcher"},
    {"status": "evaluation_error"},
    {"actual_backends_used": []},
    {"actual_backends_used": ["command"]},
    {"actual_backends_used": "command"},
    {"actual_backends_used": [None]},
    {"applicable_files_count": 2, "evaluated_files_count": 2},
    {"evaluated_files_count": -1},
    {"evaluated_files_count": True},
    {"skip_reasons": ["ok.py: read failed"]},
    {"skip_reasons": {}},
])
def test_hook_rejects_contradictory_rule_despite_passing_summary(changes, capsys):
    record = RuleCoverageRecord("ban", "ast_call", ["python_ast"], 1, 1)
    report = {
        **_CLEAN,
        "coverage_summary": asdict(summarize_coverage([record])),
        "rule_coverage": [{**asdict(record), **changes}],
    }
    assert run_passing_process(report) == 2
    assert "coverage" in capsys.readouterr().err


@pytest.mark.parametrize("ids,expected", [
    (["one", "two"], 0), (["one", "one"], 2), (["one"], 2), ([], 2),
    (["one", "two", "three"], 2), (None, 2),
])
def test_hook_requires_one_record_per_rule_when_present(ids, expected):
    def record(name):
        return RuleCoverageRecord(name, "regex", ["regex"], 1, 1)

    # Two overlapping rules can legitimately inspect the same single file.
    report = {
        **_CLEAN, "checked_guardrails": 2,
        "coverage_summary": asdict(summarize_coverage([record("one"), record("two")])),
        "rule_coverage": [asdict(record(name)) for name in ids] if ids is not None else None,
    }
    assert run_passing_process(report) == expected


@pytest.mark.parametrize("pairs,files,expected", [(4, 2, 0), (4, 3, 0), (4, 4, 0), (4, 5, 2), (3, 2, 2)])
def test_hook_reconciles_rule_file_pairs_with_distinct_files(pairs, files, expected):
    records = [RuleCoverageRecord(name, "regex", ["regex"], 2, 2) for name in ("one", "two")]
    summary = asdict(summarize_coverage(records))
    summary.update(total_applicable_files=pairs, total_evaluated_files=pairs)
    report = {
        **_CLEAN, "checked_guardrails": 2, "checked_files": files,
        "coverage_summary": summary, "rule_coverage": [asdict(r) for r in records],
    }
    assert run_passing_process(report) == expected


def test_hook_refuses_missing_json_report(capsys):
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="")):
        assert hooks._run_check(["rb", "check-guardrails", "--require-rules", "--json"]) == 2
    assert "no valid JSON" in capsys.readouterr().err


def test_windows_path_runner_and_crlf_settings(project, monkeypatch):
    root, rb = project
    scripts = rb.parent / "Scripts"
    scripts.mkdir()
    entry = rb.rename(scripts / "rb.EXE")
    monkeypatch.setattr(sys, "argv", ["rb"])
    monkeypatch.setattr(sys, "executable", str(root / "Python tools" / "python.exe"))
    monkeypatch.setattr(hooks.shutil, "which", lambda name: str(entry) if name == "rb" else None)
    settings = root / ".claude/settings.json"
    atomic_write_text(settings, '{"env": {"KEY": "preserve"}}\n', newline="\r\n")
    invoke(root, "--all")
    commands = [
        (root / ".git/hooks/pre-commit").read_text(encoding="utf-8"),
        (root / "AGENTS.md").read_text(encoding="utf-8"),
        json.loads(settings.read_bytes())["hooks"]["PostToolUse"][0]["hooks"][0]["command"],
    ]
    assert b"\r\n" in settings.read_bytes() and b"\r" not in (root / ".git/hooks/pre-commit").read_bytes()
    for text in commands:
        line = next(line for line in text.splitlines() if "check-guardrails" in line)
        args = shlex.split(line)
        assert args[0] == Path(sys.executable).as_posix()
        assert args[args.index("check-guardrails") - 1] == entry.as_posix()
        assert "--require-rules" in args and "--json" in args


@pytest.mark.parametrize("status", ["PASS", "passed"])
@pytest.mark.parametrize("second_covered", [False, True])
def test_hook_checks_per_rule_evidence_even_on_reported_success(status, second_covered, capsys):
    first = RuleCoverageRecord("working", "regex", {"regex"}, 6, 6)
    second = (
        RuleCoverageRecord("second", "ast_call", {"regex"}, 6, 6)
        if second_covered else RuleCoverageRecord("second", "ast_call", applicable_files_count=6)
    )
    report = {
        **_CLEAN,
        "status": status,
        "checked_guardrails": 2,
        "checked_files": 6,
        "coverage_summary": asdict(summarize_coverage([first, second])),
    }
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(report))):
        result = hooks._run_check(["rb", "check-guardrails", "--require-rules", "--json"])
    assert result == (0 if second_covered else 2)
    if not second_covered:
        assert "second" in capsys.readouterr().err
