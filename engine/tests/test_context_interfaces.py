"""Public context entrypoints, with network I/O replaced only at the model boundary."""

from __future__ import annotations

import json
import os

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from repobrain_engine import _cli_entry
from repobrain_engine.config import get_settings
from repobrain_engine.hub import ask_evidence, mcp_server, pipeline
from repobrain_engine.hub.ask_result import AnswerResult
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


@pytest.fixture
def project(tmp_path, commit_workspace):
    for name in ("one", "two"):
        atomic_write_text(tmp_path / name / "app.py", f"def chosen(): return '{name}'\n")
        commit_workspace(tmp_path / name)
    manifest = tmp_path / "project.json"
    atomic_write_json(
        manifest,
        {"project": "store", "members": [{"id": name, "root": name} for name in ("one", "two")]},
    )
    return manifest


def _server(root, monkeypatch, **kwargs):
    result = []
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA_DIR", str(root / ".logs"))
    monkeypatch.setattr(mcp_server.RepoBrainMCP, "run", lambda self, **k: result.append(self))
    mcp_server.serve(root, **kwargs)
    return result[0]


@pytest.mark.asyncio
async def test_task_shortcut_matches_mcp_without_exposing_project_writes(project, monkeypatch, capsys):
    _cli_entry.context_main(["chosen", "--project", str(project), "--impact"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == "context.v2"
    server = _server(project.parent, monkeypatch, project=str(project))._tool_manager
    assert server.get_tool("ask_project") is None
    assert server.get_tool("refresh_project") is None
    tool = server.get_tool("get_context")
    assert await tool.fn(None, task="chosen", schema="context.v2", impact=True) == doc
    _cli_entry.context_main(["--task", "chosen", "--project", str(project)])
    assert json.loads(capsys.readouterr().out)["schema"] == "context.v1"


def test_explicit_project_answer_uses_only_selected_repositories_and_caller_settings(
    project, monkeypatch, capsys
):
    root = project.parent
    atomic_write_text(root / ".env", "RB_HOST_MODEL=project-choice\n")
    atomic_write_text(root / "one/.env", "RB_HOST_MODEL=wrong\n")
    monkeypatch.delenv("RB_HOST_MODEL", raising=False)
    seen = []

    async def answer(workspace, question, payload):
        assert workspace == root and question == "chosen"
        assert get_settings().RB_HOST_MODEL == "project-choice"
        data = json.loads(payload)
        assert [r["id"] for r in data["repos"]] == ["one"]
        assert {r["repo"] for r in data["evidence"]} == {"one"}
        seen.append(1)
        return AnswerResult("Answer\n\nSources:\n- prose", ["one:app.py:1-1"], ["scope"])

    monkeypatch.setattr(ask_evidence, "answer_from_context", answer)
    _cli_entry.ask_main(
        ["chosen", "--project", str(project), "--workspace", str(root), "--repo", "one", "--json"]
    )
    response = json.loads(capsys.readouterr().out)
    assert response["answer"].endswith("- prose") and response["sources"] == ["one:app.py:1-1"]
    assert response["limitations"] == ["scope"]
    # a complete project answer says so: partial is present and exactly false
    assert response["partial"] is False
    assert len(seen) == 1


def test_project_answer_rejects_mid_answer_edit(project, monkeypatch, capsys):
    async def edit(workspace, question, payload):
        atomic_write_text(project.parent / "two/app.py", "def chosen(): pass\n")
        return AnswerResult("must not be shown")

    monkeypatch.setattr(ask_evidence, "answer_from_context", edit)
    with pytest.raises(SystemExit) as error:
        _cli_entry.ask_main(
            ["chosen", "--workspace", str(project.parent), "--project", str(project), "--json"]
        )
    output = capsys.readouterr()
    assert error.value.code == 1 and not output.out and "changed" in output.err


@pytest.mark.parametrize("cmd", ["ask", "refresh"])
def test_cli_scoped_failure_hides_unlabelled_key(tmp_path, cmd, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("WORKSPACE_PATH", raising=False)
    atomic_write_text(tmp_path / ".env", "OPENAI_API_KEY=offline-marker-never-echo\n")

    def fail(*args, **kwargs):
        raise RuntimeError("failure " + get_settings().OPENAI_API_KEY)

    monkeypatch.setattr(_cli_entry, f"_run_{cmd}_pipeline", fail)
    args = ["--workspace", str(tmp_path)]
    if cmd == "ask":
        args.extend(["test", "--json"])
    with pytest.raises(SystemExit) as error:
        getattr(_cli_entry, cmd + "_main")(args)
    output = capsys.readouterr()
    assert error.value.code == 1 and not output.out
    assert "failure" in output.err and "offline-marker-never-echo" not in output.err
    assert "WORKSPACE_PATH" not in os.environ


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["ask_project", "refresh_project"])
async def test_mcp_errors_scrub_scoped_secret_before_releasing_request(tmp_path, monkeypatch, tool):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    atomic_write_text(tmp_path / ".env", "OPENAI_API_KEY=offline-marker-never-echo\n")

    async def fail(*args, **kwargs):
        raise RuntimeError("error " + get_settings().OPENAI_API_KEY)

    monkeypatch.setattr(pipeline, tool.split("_")[0] + "_pipeline", fail)
    server = _server(tmp_path, monkeypatch)
    async with create_connected_server_and_client_session(server) as client:
        response = await client.call_tool(tool, {"question": "chosen"} if tool == "ask_project" else {})
    assert response.isError
    result = response.content[0].text
    assert "error" in result.lower()
    assert "offline-marker-never-echo" not in result
    assert "offline-marker-never-echo" not in (tmp_path / ".logs/rb-mcp.log").read_text()


def test_new_flags_reject_conflicts_before_any_write(tmp_path):
    cases = (
        (_cli_entry.refresh_main, ["--facts", "--scan-only"]),
        (_cli_entry.refresh_main, ["--facts", "--status"]),
        (_cli_entry.ask_main, ["chosen", "--repo", "one"]),
        (_cli_entry.context_main, ["chosen", "--task", "different"]),
    )
    for entry, flags in cases:
        with pytest.raises(SystemExit) as error:
            entry(["--workspace", str(tmp_path), *flags])
        assert error.value.code == 2
    assert not (tmp_path / ".repobrain").exists()


def test_partial_project_answer_reports_missing_coverage(tmp_path, project, monkeypatch, capsys):
    from repobrain_engine.hub.working_context import (
        WorkingContext,
        current_working_context,
        use_working_context,
    )

    (tmp_path / "two").rename(tmp_path / "unavailable")

    async def answer(workspace, question, payload):
        assert not current_working_context().prompt
        doc = json.loads(payload)
        assert doc["partial"]
        return AnswerResult("Scoped finding", limitations=doc["limitations"])

    monkeypatch.setattr(ask_evidence, "answer_from_context", answer)
    with use_working_context(WorkingContext(prompt="another workspace")):
        with pytest.raises(SystemExit) as error:
            _cli_entry.ask_main(
                ["chosen", "--project", str(project), "--workspace", str(tmp_path), "--json"]
            )
        assert current_working_context().prompt == "another workspace"
    assert error.value.code == 3
    result = json.loads(capsys.readouterr().out)
    assert result["partial"] is True
    assert any("two" in gap for gap in result["limitations"])


def test_long_description_is_bounded_without_losing_query(tmp_path, project, capsys):
    task = "chosen " + " ".join(f"detail{i}" for i in range(50))
    _cli_entry.context_main([task, "--project", str(project)])
    assert json.loads(capsys.readouterr().out)["matches"] == 2


def test_ask_invalid_scope_still_returns_json(capsys):
    with pytest.raises(SystemExit) as error:
        _cli_entry.ask_main(["test", "--repo", "one", "--json"])
    assert error.value.code == 1
    assert "--project" in json.loads(capsys.readouterr().err)["error"]
