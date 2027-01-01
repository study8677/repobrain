"""Verify managed template updates, previews and path safety."""

import json

import pytest
from rb_cli.cli import app
from rb_cli.host_adapters import (
    COMMANDS,
    END,
    HOSTS,
    START,
    check_host_adapters,
    templates_dir,
)
from typer.testing import CliRunner

runner = CliRunner()


def snapshot(root):
    return {path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in root.rglob("*")}


def invoke(*args):
    result = runner.invoke(app, [str(arg) for arg in args])
    assert result.exit_code == 0, result.output
    return result.output


def test_adapter_parity_and_init_zero_mutations(tmp_path):
    assert not check_host_adapters(templates_dir())
    root = tmp_path / "new"
    preview = json.loads(invoke("init", root, "--dry-run", "--json"))
    assert not root.exists()
    assert all(preview["files"][name] == "created" for name in HOSTS)
    root.mkdir()
    prefix, suffix = "前言\r\n".encode(), b"\r\ncustom tail"
    (root / "AGENTS.md").write_bytes(prefix + START + b"obsolete" + END + suffix)
    (root / "CLAUDE.md").write_bytes(b"my policy")
    before = snapshot(root)
    output = invoke("init", root, "--dry-run")
    assert "updated" in output and "created" in output
    assert before == snapshot(root)
    invoke("init", root)
    assert not check_host_adapters(root)
    assert (root / "CLAUDE.md").read_bytes().startswith(b"my policy\n\n")
    content = (root / "AGENTS.md").read_bytes()
    assert content.startswith(prefix) and content.endswith(suffix)
    assert b"obsolete" not in content and b"\n" not in content.replace(b"\r\n", b"")
    for name in HOSTS:
        block = (root / name).read_bytes()
        assert block.count(START) == block.count(END) == 1
        assert all(cmd.encode() in block for cmd in COMMANDS)
        managed = block.split(START)[1].split(END)[0]
        assert b"Vibe Coding in three steps" in managed
        assert b"never block edits or commits" in managed
        assert b"test-only failures" in managed
        assert b"check-guardrails" not in block and b"install-hooks" not in block
    after = snapshot(root)
    assert set(json.loads(invoke("init", root, "--dry-run", "--json"))["files"].values()) == {"unchanged"}
    invoke("init", root)
    invoke("init", root, "--force")
    assert after == snapshot(root)


def test_ambiguous_host_block_never_overwrites_text(tmp_path):
    (tmp_path / ".windsurfrules").write_bytes(START + b"keep this")
    before = snapshot(tmp_path)
    result = runner.invoke(app, ["init", str(tmp_path), "--force"])
    assert result.exit_code == 1 and "ambiguous" in result.output
    assert before == snapshot(tmp_path)
    assert ".windsurfrules" in check_host_adapters(tmp_path)


def test_doctor_reports_outdated_commands_and_init_repairs(tmp_path):
    invoke("init", tmp_path)
    path = tmp_path / ".cursorrules"
    path.write_bytes(path.read_bytes().replace(b"rb pitfall add", b"rb missing"))
    assert "rb pitfall add" in check_host_adapters(tmp_path)[path.name]
    result = runner.invoke(app, ["doctor", "-w", str(tmp_path)])
    assert ".cursorrules" in result.output and "missing commands" in result.output
    invoke("init", tmp_path)
    assert check_host_adapters(tmp_path) == {}


@pytest.mark.parametrize("content", [END + START, START + START + END, START + END + END,
                                     START + END + START + END, END])
def test_invalid_marker_order_and_duplicates_block_entire_plan(tmp_path, content):
    (tmp_path / "AGENTS.md").write_bytes(content)
    before = snapshot(tmp_path)
    for options in (["--dry-run"], ["--force"]):
        result = runner.invoke(app, ["init", str(tmp_path), *options])
        assert result.exit_code == 1 and "ambiguous" in result.output
        assert before == snapshot(tmp_path)
    assert "ambiguous" in check_host_adapters(tmp_path)["AGENTS.md"]


@pytest.mark.parametrize("collision", ["artifacts", ".repobrain", "artifacts/logs"])
def test_init_parent_collision_is_identical_in_preview_and_apply(tmp_path, collision):
    path = tmp_path / collision
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"keep")
    before = snapshot(tmp_path)
    for options in (["--dry-run"], []):
        result = runner.invoke(app, ["init", str(tmp_path), "--json", *options])
        assert result.exit_code == 1 and "directory" in json.loads(result.output)["error"]
        assert snapshot(tmp_path) == before


def test_relative_init_modes_and_missing_clinerules(tmp_path, monkeypatch):
    import os
    import stat
    from pathlib import Path

    from rb_cli.host_adapters import plan_init

    monkeypatch.chdir(tmp_path)
    target = Path("project")
    target.mkdir()
    agents = target / "AGENTS.md"
    agents.write_bytes(b"custom")
    agents.chmod(0o640)
    plan = plan_init(templates_dir(), target, force=False)
    for change in plan:
        change.apply()
    assert not check_host_adapters(target)
    if os.name != "nt":
        assert stat.S_IMODE(agents.stat().st_mode) == 0o640
        probe = tmp_path / "mode-probe"
        os.close(os.open(probe, os.O_CREAT | os.O_EXCL, 0o644))
        for name in HOSTS[1:]:
            assert stat.S_IMODE((target / name).stat().st_mode) == stat.S_IMODE(probe.stat().st_mode)
    (target / ".clinerules").unlink()
    assert check_host_adapters(target) == {".clinerules": "missing file"}


@pytest.mark.parametrize("name", ["AGENTS.md", ".clinerules", "artifacts", ".repobrain"])
def test_host_adapter_links_and_broken_links_are_refused(tmp_path, name):
    from rb_cli.host_adapters import plan_init

    target = tmp_path / "project"
    target.mkdir()
    outside = tmp_path / "external"
    directory = name not in HOSTS
    if directory:
        outside.mkdir()
    elif name != ".clinerules":
        outside.write_bytes(b"private")
    try:
        (target / name).symlink_to(outside, target_is_directory=directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege required")
        raise
    if not directory:
        assert "symlink" in check_host_adapters(target)[name]
    with pytest.raises(ValueError, match="symlink"):
        plan_init(templates_dir(), target, force=True)
    assert list(target.iterdir()) == [target / name]


def test_doctor_bounds_adapter_reads(tmp_path, monkeypatch):
    from rb_cli import host_adapters

    monkeypatch.setattr(host_adapters, "MAX_TEMPLATE_BYTES", 64)
    (tmp_path / "AGENTS.md").write_bytes(b"x" * 65)
    (tmp_path / "CLAUDE.md").mkdir()
    issues = check_host_adapters(tmp_path)
    assert "exceeds" in issues["AGENTS.md"] and "regular file" in issues["CLAUDE.md"]
