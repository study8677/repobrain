"""Agent-facing examples must work without initialization or a model."""

from __future__ import annotations

import json
from pathlib import Path
import shlex

from repobrain_engine._cli_entry import context_main
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text

ROOT = Path(__file__).resolve().parents[2]


def test_context_skill_is_discoverable_and_examples_collect_evidence(
    tmp_path, monkeypatch, capsys
):
    skill = ROOT / "skills" / "rb-context"
    for host in [".claude-plugin", ".codex-plugin"]:
        manifest = json.loads((ROOT / host / "plugin.json").read_text(encoding="utf-8"))
        assert (ROOT / manifest["skills"] / "rb-context").resolve() == skill

    doc = (skill / "SKILL.md").read_text(encoding="utf-8")
    _, metadata, body = doc.split("---", 2)
    assert "name: rb-context" in metadata
    assert "description:" in metadata
    assert "disable-model-invocation" not in metadata
    commands = [shlex.split(line)[1:] for line in body.splitlines() if line.startswith("rb-context ")]

    web = tmp_path / "web"
    atomic_write_text(web / "src/orders.ts", "export function submitRefund() { return true; }\n")
    for args in [
        ["init", "-q"],
        ["add", "src"],
        ["-c", "user.email=test@example.org", "-c", "user.name=Test",
         "-c", "commit.gpgsign=false", "commit", "-qm", "sample"],
    ]:
        run_git(args, cwd=web).check_returncode()
    atomic_write_json(tmp_path / "shop.json", {
        "project": "shop", "members": [{"id": "web", "root": "web"}],
    })
    for args in (commands[0], next(c for c in commands if "--impact" in c)):
        monkeypatch.chdir(tmp_path if "--project" in args else web)
        context_main(args)
        payload = json.loads(capsys.readouterr().out)
        assert not payload["partial"]
        assert any(item["path"] == "src/orders.ts" for item in payload["evidence"])
    assert not (web / ".repobrain").exists()


def test_agent_templates_prefer_context_without_forcing_model_calls():
    templates = ROOT / "cli" / "src" / "rb_cli" / "templates"
    for name in (
        "AGENTS.md", "CONTEXT.md", "CLAUDE.md", ".cursorrules", ".clinerules",
        ".windsurfrules", ".github/copilot-instructions.md", ".trae/rules/project_rules.md",
    ):
        doc = (templates / name).read_text(encoding="utf-8")
        assert "rb-context" in doc, name
        if "rb-ask" in doc:
            assert doc.index("rb-context") < doc.index("rb-ask"), name
            assert "MUST" not in doc, name
