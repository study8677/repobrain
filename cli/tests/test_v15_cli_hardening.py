"""File transactions and CLI boundary regressions."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from rb_cli import cli, host_adapters
from rb_cli.commands import common
from repobrain_engine.config import use_workspace_settings
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_text
from typer.testing import CliRunner


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    run_git(["init", "-q", "--template="], cwd=root).check_returncode()
    return root


@pytest.mark.parametrize("edit", ["append", "replace", "create", "identical_replacement"])
def test_changed_files_never_overwritten_by_plans(project, edit):
    path = project / "AGENTS.md"
    original = "user instructions\n"
    if edit != "create":
        atomic_write_text(path, original)
    plans = host_adapters.plan_init(host_adapters.templates_dir(), project, force=True)
    change = next(change for change in plans if change.path == path)
    if edit == "append":
        with path.open("ab") as stream:
            stream.write(b" ")
    else:
        atomic_write_text(path, original if edit == "identical_replacement" else '{"env":{"KEEP":"yes"}}')
    newer = path.read_bytes()
    with pytest.raises(ValueError, match="changed"):
        change.apply()
    assert path.read_bytes() == newer


def test_editor_replacement_during_publication_is_restored(project, monkeypatch):
    path = project / "CLAUDE.md"
    atomic_write_text(path, "user instructions")
    plans = host_adapters.plan_init(host_adapters.templates_dir(), project, force=False)
    change = next(plan for plan in plans if plan.path == path)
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
        with host_adapters.install_lock(project):
            changes = host_adapters.plan_init(host_adapters.templates_dir(), project, force=False)
            for change in changes:
                change.apply()
            return {c.path.name: c.action for c in changes}

    with ThreadPoolExecutor(max_workers=3) as workers:
        results = [job.result() for job in [workers.submit(install) for _ in range(3)]]
    for name in host_adapters.HOSTS:
        assert sorted(r[Path(name).name] for r in results) == ["created", "unchanged", "unchanged"]


@pytest.mark.parametrize("args", [
    ["init"], ["ask"], ["ask", "hello", "--project"], ["ask", "hello", "-w"],
    ["context", "--task"], ["context", "--repo"], ["refresh", "--project"],
    ["doctor", "--workspace"], ["pitfall", "extract", "--since"], ["pitfall", "add", "problem", "--rule"],
])
@pytest.mark.parametrize("blank", ["", "  \t"])
def test_blank_explicit_cli_values_never_dispatch(tmp_path, monkeypatch, args, blank):
    monkeypatch.chdir(tmp_path)
    backend = Mock()
    monkeypatch.setattr(host_adapters, "plan_init", backend)
    monkeypatch.setattr(common, "run_hub", backend)
    result = CliRunner().invoke(cli.app, [*args, blank])
    assert result.exit_code == 2 and "empty or whitespace-only" in result.output
    backend.assert_not_called()


@pytest.mark.parametrize("args", [
    ["init"], ["ask", "query", "-w"], ["context", "--project"], ["pitfall", "list", "-w"],
])
def test_path_expansion_error_is_one_json_error(args):
    result = CliRunner().invoke(cli.app, [*args, "~rb-unknown-v15/path", "--json"])
    assert result.exit_code == 1 and json.loads(result.output)["error"]


@pytest.mark.parametrize("path,code", [("  ", 2), ("~rb-unknown-v15/path", 1)])
def test_refresh_status_path_errors_are_json(path, code, monkeypatch):
    backend = Mock()
    monkeypatch.setattr(common, "run_hub", backend)
    result = CliRunner().invoke(cli.app, ["refresh", "--status", "--workspace", path])
    assert result.exit_code == code and json.loads(result.output)["error"]
    backend.assert_not_called()


def test_doctor_rejects_file_workspace(tmp_path):
    file = tmp_path / "file"
    file.touch()
    result = CliRunner().invoke(cli.app, ["doctor", "-w", str(file)])
    assert result.exit_code == 1 and "not a directory" in result.output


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
