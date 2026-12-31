"""Tests for living-knowledge MCP tools: record_pitfall, record_decision, check_guardrails."""

from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from repobrain_engine.hub import mcp_server
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


def _build_server(workspace: Path, monkeypatch, **kwargs):
    captured = []
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA_DIR", str(workspace / "_mcp_logs"))
    monkeypatch.setattr(mcp_server.RepoBrainMCP, "run", lambda self, **kw: captured.append(self))
    mcp_server.serve(workspace, **kwargs)
    return captured[0]


@asynccontextmanager
async def _stdio_session(tmp_path: Path, *args: str):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "repobrain_engine.hub.mcp_server", *args],
        cwd=tmp_path,
        env={
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "CLAUDE_PLUGIN_DATA_DIR": str(tmp_path / "_mcp_logs"),
        },
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()
        yield client


@pytest.mark.asyncio
async def test_mcp_registers_living_knowledge_tools_and_rejects_extra_args(
    tmp_path: Path, monkeypatch
) -> None:
    """Single-workspace server exposes the 3 living-knowledge tools with strict schemas."""
    server = _build_server(tmp_path, monkeypatch)
    tools = {tool.name: tool for tool in await server.list_tools()}

    for name in ("record_pitfall", "record_decision", "check_guardrails"):
        assert name in tools
        schema = tools[name].inputSchema
        assert schema["additionalProperties"] is False
        assert "workspace" not in schema["properties"]
        assert "ctx" not in schema["properties"]
        with pytest.raises(ValueError, match=f"Unsupported {name} argument"):
            await server.call_tool(name, {"workspace": str(tmp_path.parent)})


@pytest.mark.asyncio
async def test_project_manifest_mode_keeps_only_get_context(tmp_path: Path, monkeypatch) -> None:
    """Multi-repo --project mode remains strictly read-only with only get_context."""
    manifest = tmp_path / "project.json"
    atomic_write_json(manifest, {"project": "demo", "members": []})
    server = _build_server(tmp_path, monkeypatch, project=str(manifest))
    tools = await server.list_tools()
    assert [tool.name for tool in tools] == ["get_context"]


@pytest.mark.asyncio
async def test_mcp_record_pitfall_two_hit_escalation_and_check_guardrails(tmp_path: Path) -> None:
    """End-to-end stdio MCP test: 2-hit pitfall escalation, guardrail FAIL/PASS, and drift."""
    ws = tmp_path / "repo"
    atomic_write_text(ws / "src" / "bad.py", "def run():\n    return os.system('ls')\n")
    atomic_write_text(ws / "src" / "good.py", "def ok():\n    return 1\n")

    async with _stdio_session(tmp_path, "--workspace", str(ws)) as client:
        tool_names = {t.name for t in (await client.list_tools()).tools}
        assert {"record_pitfall", "record_decision", "check_guardrails"} <= tool_names

        # 1st hit: created, active
        first = await client.call_tool(
            "record_pitfall",
            {
                "title": "Avoid os.system",
                "symptom": "Shell escaping bugs with `os.system(`",
                "prevention_rule": "Never call `os.system(`; use subprocess.run instead.",
                "scope": ["src"],
                "anchors": ["src/bad.py:2"],
                "terms": ["subprocess"],
            },
        )
        assert not first.isError, first.content
        first_data = first.structuredContent
        assert first_data["status"] == "active"
        assert first_data["recurrence_count"] == 1
        assert first_data["recording"]["action"] == "created"
        assert first_data["recording"]["escalated"] is False
        assert first_data["guardrail"] is None

        # 2nd hit: merged, escalated to guardrail
        second = await client.call_tool(
            "record_pitfall",
            {
                "title": "Avoid os.system",
                "symptom": "Shell escaping bugs with `os.system(`",
                "prevention_rule": "Never call `os.system(`; use subprocess.run instead.",
                "scope": ["src"],
            },
        )
        assert not second.isError, second.content
        second_data = second.structuredContent
        assert second_data["status"] == "graduated_to_guardrail"
        assert second_data["recurrence_count"] == 2
        assert second_data["recording"]["action"] == "merged"
        assert second_data["recording"]["escalated"] is True
        assert second_data["guardrail"]["forbidden_regex"] == r"os\.system\("

        # check_guardrails -> FAIL on whole workspace
        fail = await client.call_tool("check_guardrails", {})
        assert not fail.isError, fail.content
        fail_data = fail.structuredContent
        assert fail_data["status"] == "FAIL"
        assert fail_data["passed"] is False
        assert fail_data["exit_code"] == 1
        assert len(fail_data["violations"]) == 1
        v = fail_data["violations"][0]
        assert v["file"] == "src/bad.py"
        assert v["line"] == 2
        assert "os.system" in v["snippet"]
        assert "subprocess.run" in v["prevention_rule"]

        # check_guardrails -> PASS on clean target_paths
        clean = await client.call_tool("check_guardrails", {"target_paths": ["src/good.py"]})
        assert not clean.isError, clean.content
        clean_data = clean.structuredContent
        assert clean_data["status"] == "PASS"
        assert clean_data["passed"] is True
        assert clean_data["exit_code"] == 0
        assert clean_data["violations"] == []

        # Drift anchor -> include_drifted=False skips with warning
        atomic_write_text(ws / "src" / "bad.py", "# changed\ndef run():\n    return os.system('ls')\n")
        skipped = await client.call_tool("check_guardrails", {"include_drifted": False})
        assert not skipped.isError, skipped.content
        assert skipped.structuredContent["status"] == "no_executable_guardrails"
        assert any("include_drifted=False" in w for w in skipped.structuredContent["warnings"])


@pytest.mark.asyncio
async def test_mcp_record_decision_creates_updates_and_mirrors_log_md(tmp_path: Path) -> None:
    """record_decision populates decisions.jsonl + decisions/log.md and supports dict anchors."""
    ws = tmp_path / "repo"
    atomic_write_text(ws / "api" / "auth.py", "def verify_token(token):\n    return bool(token)\n")

    async with _stdio_session(tmp_path, "--workspace", str(ws)) as client:
        created = await client.call_tool(
            "record_decision",
            {
                "decision": "Enforce JWT verification in api/auth.py",
                "rationale": "Centralises auth checks for every endpoint",
                "title": "Centralised JWT verification",
                "invariants": ["All API routes call verify_token before accessing DB"],
                "scope": ["api/auth.py"],
                "anchors": [
                    {
                        "file": "api/auth.py",
                        "line": 1,
                        "end_line": 2,
                        "symbol": "verify_token",
                    }
                ],
                "decision_id": "jwt-central",
            },
        )
        assert not created.isError, created.content
        data = created.structuredContent
        assert data["id"] == "jwt-central"
        assert data["recording"]["action"] == "created"
        assert data["recording"]["log_md"] == ".repobrain/decisions/log.md"
        assert data["anchors"][0]["symbol"] == "verify_token"
        assert len(data["anchors"][0]["sha256"]) == 64

        log_md = (ws / ".repobrain" / "decisions" / "log.md").read_text(encoding="utf-8")
        assert "Enforce JWT verification in api/auth.py" in log_md

        # Upsert updates decisions.jsonl without duplicating log.md
        updated = await client.call_tool(
            "record_decision",
            {
                "decision": "Enforce JWT verification in api/auth.py",
                "rationale": "Centralises auth checks and audit logging",
                "decision_id": "jwt-central",
            },
        )
        assert not updated.isError, updated.content
        assert updated.structuredContent["recording"]["action"] == "updated"
        assert updated.structuredContent["recording"]["log_md"] is None
        assert (ws / ".repobrain" / "decisions" / "log.md").read_text(encoding="utf-8") == log_md


@pytest.mark.asyncio
async def test_mcp_error_handling_secret_redaction_and_env_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    """Errors redact secrets and log diagnostics; tool calls never mutate os.environ."""
    ws = tmp_path / "repo"
    ws.mkdir()
    sentinel = "ORIGINAL_WORKSPACE_ENV"
    monkeypatch.setenv("WORKSPACE_PATH", sentinel)
    server = _build_server(ws, monkeypatch)

    record_pitfall_fn = server._tool_manager.get_tool("record_pitfall").fn
    record_decision_fn = server._tool_manager.get_tool("record_decision").fn
    check_guardrails_fn = server._tool_manager.get_tool("check_guardrails").fn

    # Secret in input gets redacted in stored record (with explicit guardrail so check_guardrails scans)
    secret = "sk-test-secret-999999"
    stored = await record_pitfall_fn(
        title="Secret leak guard",
        symptom=f"Logged OPENAI_API_KEY={secret}",
        prevention_rule="Always call redact_secrets before logging.",
        forbidden_regex=r"raw_secret_print\(",
    )
    assert secret not in json.dumps(stored)
    assert secret not in (ws / ".repobrain" / "pitfalls.jsonl").read_text(encoding="utf-8")
    assert os.environ["WORKSPACE_PATH"] == sentinel

    # Validation error raises ValueError with redacted message and diagnostic log path
    with pytest.raises(ValueError) as exc_info:
        await record_decision_fn(
            decision="Valid",
            rationale="Valid",
            anchors=[f"../escape-{secret}.py"],
        )
    err_text = str(exc_info.value)
    assert "Error: record_decision failed:" in err_text
    assert "Diagnostic log:" in err_text
    assert secret not in err_text
    log_text = (ws / "_mcp_logs" / "rb-mcp.log").read_text(encoding="utf-8")
    assert secret not in log_text

    # check_guardrails on missing target_paths raises formatted ValueError (redacted)
    with pytest.raises(ValueError) as check_exc:
        await check_guardrails_fn(target_paths=[f"does-not-exist-{secret}.py"])
    check_err = str(check_exc.value)
    assert "check_guardrails failed" in check_err
    assert secret not in check_err

    assert os.environ["WORKSPACE_PATH"] == sentinel

@pytest.mark.asyncio
async def test_diagnose_living_knowledge_is_read_only_and_workspace_scoped(tmp_path, monkeypatch):
    server = _build_server(tmp_path, monkeypatch)
    name = "diagnose_living_knowledge"
    tool = next(item for item in await server.list_tools() if item.name == name)
    assert tool.annotations.readOnlyHint and not tool.inputSchema["properties"]
    with pytest.raises(ValueError, match="Unsupported diagnose_living_knowledge"):
        await server.call_tool(name, {"workspace": ".."})
    diagnose = server._tool_manager.get_tool(name).fn
    assert not (await diagnose())["store_present"]
    assert not (tmp_path / ".repobrain").exists()
    atomic_write_text(tmp_path / ".repobrain/decisions.jsonl", '{"broken":')
    assert (await diagnose())["status"] == "error"


@pytest.mark.asyncio
async def test_stdio_diagnosis_annotations_and_write_previews(tmp_path, monkeypatch):
    server = _build_server(tmp_path, monkeypatch)
    assert "diagnose_living_knowledge" in server.instructions
    ws = tmp_path / "repo"
    ws.mkdir()
    async with _stdio_session(tmp_path, "--workspace", str(ws)) as client:
        tools = {item.name: item for item in (await client.list_tools()).tools}
        for name in ("get_context", "diagnose_living_knowledge", "check_guardrails"):
            assert tools[name].annotations.readOnlyHint
        for name, args in (
            ("record_pitfall", {"title": "Bug", "symptom": "Crash", "prevention_rule": "Validate"}),
            ("record_decision", {"decision": "Use SQLite", "rationale": "Local storage"}),
        ):
            assert tools[name].inputSchema["properties"]["dry_run"]["default"] is False
            preview = await client.call_tool(name, dict(args, dry_run=True))
            assert not preview.isError and preview.structuredContent["dry_run"]
            if name == "record_pitfall":
                for field in ("confidence", "decay_factor", "promotion_eligible",
                              "promotion_reason", "match_score", "match_reason"):
                    assert field in preview.structuredContent and field in tools[name].description
        response = await client.call_tool("diagnose_living_knowledge", {})
        assert not response.isError and not response.structuredContent["store_present"]
        assert not (ws / ".repobrain").exists()
        atomic_write_text(ws / ".repobrain/pitfalls.jsonl", "broken")
        response = await client.call_tool("diagnose_living_knowledge", {})
        assert not response.isError and response.structuredContent["status"] == "error"
        assert response.structuredContent["files"]["pitfalls.jsonl"]["errors"][0]["line"] == 1
        assert not (ws / ".repobrain/living_knowledge.lock").exists()


@pytest.mark.asyncio
async def test_rebaseline_requires_explicit_apply(tmp_path, monkeypatch):
    from repobrain_engine.hub import living_knowledge as lk

    server = _build_server(tmp_path, monkeypatch)
    tool = server._tool_manager.get_tool("rebaseline_anchors").fn
    atomic_write_text(tmp_path / "jobs.py", "run()")
    lk.record_decision(tmp_path, decision_id="job", decision="Schedule", rationale="IO",
                       anchors=["jobs.py"])
    atomic_write_text(tmp_path / "jobs.py", "run(2)")
    assert (await tool(record_id="job"))["dry_run"]
    assert lk.load_decisions(tmp_path)[0]["is_drifted"]
    with pytest.raises(ValueError, match="Unsupported rebaseline_anchors"):
        await server.call_tool("rebaseline_anchors", {"workspace": ".."})
    assert (await tool(all_stale=True, dry_run=False))["updated"] == 1
    assert lk.load_decisions(tmp_path)[0]["is_fresh"]


@pytest.mark.asyncio
async def test_extract_pitfalls_mcp_is_read_only(tmp_path, monkeypatch, commit_workspace):
    from repobrain_engine.hub._utils import run_git

    atomic_write_text(tmp_path / "app.py", "round(amount)")
    commit_workspace(tmp_path)
    atomic_write_text(tmp_path / "app.py", "ratio_cents(amount)")
    atomic_write_text(tmp_path / "test_app.py", "test")
    commit_workspace(tmp_path)
    result = run_git(["commit", "--amend", "-qm", "fix: prevent crash"], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    server = _build_server(tmp_path, monkeypatch)
    tool = next(t for t in await server.list_tools() if t.name == "extract_pitfalls")
    assert tool.annotations.readOnlyHint
    assert set(tool.inputSchema["properties"]) == {"since", "limit"}
    for args in ({"write_drafts": True}, {"workspace": ".."}):
        with pytest.raises(ValueError, match="Unsupported extract_pitfalls"):
            await server.call_tool(tool.name, args)
    preview = await server._tool_manager.get_tool(tool.name).fn(limit=1)
    assert preview["drafts"][0]["scope"] == ["app.py"]
    assert preview["written"] == 0 and not (tmp_path / ".repobrain").exists()


@pytest.mark.asyncio
async def test_log_mistake_mcp_is_workspace_scoped(tmp_path, monkeypatch, commit_workspace):
    atomic_write_text(tmp_path / "app.py", "return datetime.now()")
    commit_workspace(tmp_path)
    atomic_write_text(tmp_path / "app.py", "return datetime.now(timezone.utc)")
    server = _build_server(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Unsupported log_mistake"):
        await server.call_tool("log_mistake", {"workspace": ".."})
    tool = server._tool_manager.get_tool("log_mistake").fn
    preview = await tool(from_diff="working", dry_run=True)
    assert preview["draft"]["kind"] == "timezone" and not (tmp_path / ".repobrain").exists()
    recorded = await tool(from_diff="working", test_failure="naive timestamp")
    assert recorded["guardrail"] is None and not recorded["recording"]["escalated"]
    assert recorded["status"] == "candidate_draft" and recorded["enforcement"] == "advisory_only"
    assert recorded["draft"]["candidate_forbidden_regex"] == preview["draft"]["candidate_forbidden_regex"]
    assert recorded["symptom"] == "naive timestamp"
    control = tmp_path / ".repobrain"
    assert json.loads((control / "pitfall_drafts.jsonl").read_text(encoding="utf-8")) == recorded["draft"]
    assert not (control / "pitfalls.jsonl").exists() and not (control / "guardrails.json").exists()
    check = server._tool_manager.get_tool("check_guardrails").fn
    assert (await check())["status"] == "no_executable_guardrails"
