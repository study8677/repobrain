import json

import pytest
from typer.testing import CliRunner

from rb_cli.cli import _get_templates_dir, app
from rb_cli.host_adapters import COMMANDS, END, HOSTS, START, check_host_adapters


runner = CliRunner()


def snapshot(root):
    return {path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
            for path in root.rglob("*")}


def invoke(*args):
    result = runner.invoke(app, [str(arg) for arg in args])
    assert result.exit_code == 0, result.output
    return result.output


def test_adapter_parity_and_init_zero_mutations(tmp_path):
    assert not check_host_adapters(_get_templates_dir())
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
        assert b"Never generate KB docs for test files" in managed
        assert b"Do not log test-only failures or fixture changes as pitfalls, rules, or decisions" in managed
        assert b"Anchor it to the affected production code" in managed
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
    path.write_bytes(path.read_bytes().replace(b"rb log-pitfall", b"rb missing"))
    assert "rb log-pitfall" in check_host_adapters(tmp_path)[path.name]
    result = runner.invoke(app, ["doctor", "-w", str(tmp_path)])
    assert ".cursorrules" in result.output and "missing commands" in result.output
    invoke("init", tmp_path)
    assert check_host_adapters(tmp_path) == {}


@pytest.mark.parametrize("kind", ["pitfall", "decision"])
def test_preview_validates_and_predicts_writes(tmp_path, kind):
    pytest.importorskip("repobrain_engine")
    (tmp_path / "app.py").write_bytes(b"call()\n")
    args = (["log-pitfall", "-t", "Bad calls", "-s", "Freezes", "-r", "Avoid `call()`"]
            if kind == "pitfall" else ["log-decision", "Use queue", "Ordering"])
    args.extend(["-w", str(tmp_path)])
    (tmp_path / "test_app.py").write_bytes(b"call()\n")
    test_only = runner.invoke(app, args + ["--anchor", "test_app.py:1"])
    assert test_only.exit_code == 2 and "Test-only anchors" in test_only.output
    assert not (tmp_path / ".repobrain").exists()
    bad = runner.invoke(app, args + ["--anchor", "app.py:2", "--dry-run"])
    assert bad.exit_code == 2 and not (tmp_path / ".repobrain").exists()
    args.extend(["--anchor", "test_app.py:1", "--anchor", "app.py:1"])
    output = invoke(*args, "--dry-run")
    assert "Dry run" in output and "sha256" in output and "is_fresh" in output
    assert not (tmp_path / ".repobrain").exists()
    invoke(*args, "--json")
    before = snapshot(tmp_path)
    preview = json.loads(invoke(*args, "--json", "--dry-run"))
    assert before == snapshot(tmp_path)
    assert [a["file"] for a in preview["anchors"]] == ["app.py"]
    assert preview["dry_run"] and preview["confidence"] > 0 and preview["is_fresh"]
    if kind == "pitfall":
        assert preview["match_score"] == 1 and preview["match_reason"]
        assert preview["recording"]["escalated"] and preview["promotion_eligible"]
    actual = json.loads(invoke(*args, "--json"))
    for key in ("id", "recording", "anchors", "status", "confidence"):
        assert preview[key] == actual[key]


def test_doctor_and_migrate(tmp_path):
    pytest.importorskip("repobrain_engine")
    root = tmp_path / ".repobrain"
    root.mkdir()
    store = root / "guardrails.json"
    store.write_bytes(b'{"schema_version":1,"guardrails":[]}')
    before = snapshot(tmp_path)
    result = runner.invoke(app, ["doctor", "-w", str(tmp_path)])
    assert "migration needed" in result.output and "rb migrate --dry-run" in result.output
    args = ["migrate", "-w", str(tmp_path)]
    preview = json.loads(invoke(*args, "--dry-run", "--json"))
    assert snapshot(tmp_path) == before
    done = json.loads(invoke(*args, "--json"))
    assert done["changes"] == preview["changes"] and done["files_changed"] == 1
    assert (tmp_path / done["backups"][0]).read_bytes() == before[store.relative_to(tmp_path)][1]
    assert "Migration complete" in invoke(*args)
    assert json.loads(invoke(*args, "--json"))["files_changed"] == 0
    store.write_bytes(b"{bad")
    result = runner.invoke(app, ["doctor", "-w", str(tmp_path)])
    assert result.exit_code == 1 and "malformed JSON" in result.output
    result = runner.invoke(app, args + ["--json"])
    assert result.exit_code == 1 and "malformed JSON" in json.loads(result.output)["error"]


def test_doctor_displays_near_duplicates_and_regex_findings(tmp_path):
    pytest.importorskip("repobrain_engine")
    invoke("init", tmp_path)
    for identifier in ("one", "two"):
        invoke("log-pitfall", "-w", tmp_path, "--id", identifier, "-t", "Test", "-s", "Fails",
               "-r", "Avoid it", "--forbidden-regex", "(a+)+")
    message = runner.invoke(app, ["doctor", "-w", str(tmp_path)]).output
    assert "managed commands are consistent" in message
    assert "Near duplicates" in message and "repeated group" in message


@pytest.mark.parametrize("command", [
    ["log-decision", "Local", "Reliable", "--dry-run"],
    ["log-pitfall", "-t", "Test", "-s", "Fails", "-r", "Avoid it"],
    ["check-guardrails"],
    ["migrate", "--dry-run"],
])
def test_invalid_stores_are_cli_errors_with_no_replacement(tmp_path, command):
    pytest.importorskip("repobrain_engine")
    root = tmp_path / ".repobrain"
    root.mkdir()
    for filename in ("pitfalls.jsonl", "decisions.jsonl"):
        (root / filename).write_bytes(b"{")
    result = runner.invoke(app, command + ["--json", "-w", str(tmp_path)])
    assert result.exit_code == 1 and "malformed JSON" in json.loads(result.output)["error"]
    assert all(p.read_bytes() == b"{" for p in root.glob("*.jsonl"))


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
    plan = plan_init(_get_templates_dir(), target, force=False)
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
        plan_init(_get_templates_dir(), target, force=True)
    assert list(target.iterdir()) == [target / name]


def test_doctor_bounds_adapter_reads(tmp_path, monkeypatch):
    from rb_cli import host_adapters

    monkeypatch.setattr(host_adapters, "MAX_TEMPLATE_BYTES", 64)
    (tmp_path / "AGENTS.md").write_bytes(b"x" * 65)
    (tmp_path / "CLAUDE.md").mkdir()
    issues = check_host_adapters(tmp_path)
    assert "exceeds" in issues["AGENTS.md"] and "regular file" in issues["CLAUDE.md"]
