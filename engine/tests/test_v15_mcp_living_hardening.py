"""Regression coverage for the MCP, CLI entrypoint and living-store contracts."""
from __future__ import annotations

import asyncio
import errno
import json
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import McpError, types
from mcp.shared.memory import create_connected_server_and_client_session

from repobrain_engine import _cli_entry as entry
from repobrain_engine.hub import context_pipeline, failure_signals, mcp_server, pitfall_extraction
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.contracts import GroupFactsDocument
from repobrain_engine.hub.storage import atomic_write_text

_PITFALL = dict(title="Amounts", symptom="Wrong amount", prevention_rule="Use cents")
_DECISION = dict(decision="Use cents", rationale="Avoid rounding")
_FAILURE = "FAILED tests/test_total.py::test_total - ValueError: incorrect amount"


def _server(root, monkeypatch, **kwargs):
    servers = []
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA_DIR", str(root / "logs"))
    monkeypatch.setattr(mcp_server.RepoBrainMCP, "run", lambda self, **kw: servers.append(self))
    mcp_server.serve(root, **kwargs)
    return servers[0]


async def _wait_until(ready):
    """Bound worker synchronization even if a thread cannot wake the event loop."""
    async def wait():
        while not ready():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait(), timeout=5)


async def _call(client, name, args):
    return await asyncio.wait_for(client.call_tool(name, args), timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("name, arguments", [
    ("record_decision", _DECISION),
    ("record_pitfall", _PITFALL),
    ("log_mistake", {"from_diff": "staged"}),
    ("rebaseline_anchors", {"all_stale": True, "dry_run": False}),
])
async def test_mcp_cancellation_while_waiting_for_writer(tmp_path, monkeypatch, name, arguments):
    if name == "rebaseline_anchors":
        source = tmp_path / "payments.py"
        atomic_write_text(source, "total = 1")
        lk.record_decision(tmp_path, **_DECISION, anchors=["payments.py"])
        atomic_write_text(source, "total = 2")
    if name == "log_mistake":
        draft, = failure_signals.ingest_failure_signals(tmp_path, test_output=_FAILURE)
        monkeypatch.setattr(pitfall_extraction, "diff_candidate", lambda *a, **kw: draft)
    server = _server(tmp_path, monkeypatch)
    writes = Mock()
    monkeypatch.setattr(lk, "atomic_write_text", writes)
    monkeypatch.setattr(failure_signals, "atomic_write_text", writes)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    @contextmanager
    def held_lock(root):
        entered.set()
        try:
            assert release.wait(10)
            yield True
        finally:
            done.set()

    monkeypatch.setattr(lk, "_store_lock", held_lock)
    async with create_connected_server_and_client_session(server) as client:
        request_id = client._request_id
        call = asyncio.create_task(client.call_tool(name, arguments))
        try:
            await _wait_until(entered.is_set)
            await client.send_notification(types.ClientNotification(
                types.CancelledNotification(params=types.CancelledNotificationParams(requestId=request_id))
            ))
            with pytest.raises(McpError, match="cancelled"):
                await asyncio.wait_for(call, timeout=5)
        finally:
            release.set()
        await _wait_until(done.is_set)
    writes.assert_not_called()


@pytest.mark.parametrize("before_commit", [True, False])
def test_decision_commit_boundary(tmp_path, monkeypatch, before_commit):
    signal = threading.Event()
    original = lk._legacy_log_content
    write = lk.atomic_write_text

    def build_log(*args):
        if before_commit:
            signal.set()
        return original(*args)

    def write_and_cancel(*args, **kwargs):
        write(*args, **kwargs)
        signal.set()

    monkeypatch.setattr(lk, "_legacy_log_content", build_log)
    monkeypatch.setattr(lk, "atomic_write_text", write_and_cancel)
    with lk.cancellable_mutation(signal):
        if before_commit:
            with pytest.raises(lk.LivingKnowledgeError, match="cancelled"):
                lk.record_decision(tmp_path, **_DECISION)
        else:
            lk.record_decision(tmp_path, **_DECISION)
    for name in (lk.DECISIONS_FILENAME, lk.LEGACY_DECISIONS_RELPATH):
        assert (tmp_path / ".repobrain" / name).exists() is not before_commit


@pytest.mark.asyncio
async def test_mcp_input_schema_and_wire_validation(tmp_path, monkeypatch):
    server = _server(tmp_path, monkeypatch)
    backend = Mock(return_value={"ok": True})
    monkeypatch.setattr(context_pipeline, "query_context", backend)
    monkeypatch.setattr(pitfall_extraction, "extract_pitfalls", backend)
    async with create_connected_server_and_client_session(server) as client:
        schemas = {tool.name: tool.inputSchema["properties"] for tool in (await client.list_tools()).tools}
        for name, key, low, high in (("get_context", "budget", 512, 100000),
                                     ("extract_pitfalls", "limit", 1, 500)):
            field = schemas[name][key]
            assert (field["type"], field["minimum"], field["maximum"]) == ("integer", low, high)
            for value in (True, str(low), low - 1, low, high, high + 1):
                accepted = type(value) is int and low <= value <= high
                response = await _call(client, name, {key: value})
                assert response.isError is not accepted, response.content
        assert schemas["get_context"]["schema"]["enum"] == ["context.v1", "context.v2"]
        for args in ({"schema": "v8"}, {"impact": "true"}, {"files": '["file.py"]'}):
            assert (await _call(client, "get_context", args)).isError
        for version in ("context.v1", "context.v2"):
            assert not (await _call(client, "get_context", {"schema": version})).isError
    assert backend.call_count == 6


@pytest.mark.asyncio
async def test_root_deadline_cancels_wait_and_session_can_continue(tmp_path, monkeypatch):
    from mcp.server.session import ServerSession

    server = _server(tmp_path, monkeypatch, discover_roots=True)
    cancelled = asyncio.Event()

    async def roots(session):
        if cancelled.is_set():
            return types.ListRootsResult(roots=[types.Root(uri=tmp_path.as_uri())])
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def advertise_roots(ctx):
        pytest.fail("The session's list_roots implementation is isolated in this test.")

    monkeypatch.setattr(ServerSession, "list_roots", roots)
    monkeypatch.setattr(mcp_server, "_ROOTS_TIMEOUT_SECONDS", 0.03)
    async with create_connected_server_and_client_session(server, list_roots_callback=advertise_roots) as client:
        first = await _call(client, "diagnose_living_knowledge", {})
        assert first.isError and cancelled.is_set()
        assert "timed out" in first.content[0].text and "--workspace" in first.content[0].text
        assert not (await _call(client, "diagnose_living_knowledge", {})).isError


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EROFS, errno.EACCES])
async def test_mcp_logging_failure_preserves_errors(tmp_path, monkeypatch, capsys, code):
    server = _server(tmp_path, monkeypatch)
    monkeypatch.setattr(mcp_server, "_log_mcp_event", Mock(side_effect=OSError(code, "log unavailable")))
    async with create_connected_server_and_client_session(server) as client:
        response = await _call(client, "record_decision", {**_DECISION, "decision": ""})
        assert response.isError
        message = response.content[0].text
        assert "decision must be a non-empty string" in message and "log unavailable" in message
        invalid = await _call(client, "get_context", {"budget": 1})
        assert invalid.isError and "budget" in invalid.content[0].text
        assert "log unavailable" in invalid.content[0].text
    monkeypatch.setattr(sys, "argv", ["rb-mcp", "--workspace", str(tmp_path / "missing")])
    with pytest.raises(SystemExit) as failure:
        mcp_server.main()
    stderr = capsys.readouterr().err
    assert failure.value.code == 1 and "Traceback" not in stderr
    assert "workspace is not a directory" in stderr and "log unavailable" in stderr


@pytest.mark.parametrize("reverse", [True, False])
def test_canonical_help_precedes_original_and_shorthand_must_be_unique(monkeypatch, reverse):
    from repobrain_engine.mcp_client import MCPClientManager, MCPTool
    from repobrain_engine.tools import mcp_tools

    manager = MCPClientManager()
    names = [("one", "mcp_two_lookup"), ("two", "lookup"), ("three", "lookup")]
    for server, name in reversed(names) if reverse else names:
        tool = MCPTool(name, "description", server, {"title": server}, name)
        manager.servers[server] = SimpleNamespace(connected=True, tools=[tool])
    monkeypatch.setattr(mcp_tools, "_get_mcp_manager", lambda: manager)
    monkeypatch.setattr(mcp_tools, "settings", SimpleNamespace(MCP_TOOL_PREFIX="mcp_"))
    for query in ("mcp_two_lookup", "two_lookup"):
        assert '"title": "two"' in mcp_tools.get_mcp_tool_help(query)
    assert "Ambiguous" in mcp_tools.get_mcp_tool_help("lookup")


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("paths", ["app.py", None, ("app.py",), [None], [17], [{}], [b"app.py"]])
def test_claim_paths_are_validated_before_normalization(paths, strict):
    claim = dict(claim_id="a", claim_type="api", statement="Totals", source_files=paths)
    doc = dict(module="billing", group_name="api", claims=[claim])
    with pytest.raises(ValueError, match=r"claims\.0\.source_files"):
        GroupFactsDocument.model_validate(doc, strict=strict)
    claim["source_files"] = [" app.py ", "test.py", "app.py", ""]
    assert GroupFactsDocument.model_validate(doc, strict=strict).claims[0].source_files == ["app.py", "test.py"]


@pytest.mark.parametrize("field", ["message", "title", "ci_check_snippet", "pattern", "scope_glob"])
@pytest.mark.parametrize("value", ["bad\ud800", "bad\udfff", "bad\0"])
def test_guardrail_text_rejected_by_diagnostics_and_update(tmp_path, field, value):
    rule = dict(id="check", matcher="regex", pattern="round")
    rule[field] = [value] if field == "scope_glob" else value
    path = tmp_path / ".repobrain" / lk.GUARDRAILS_FILENAME
    atomic_write_text(path, json.dumps({"schema_version": 2, "guardrails": [rule]}))
    before = path.read_bytes()
    report = lk.diagnose_living_knowledge(tmp_path)
    details = report["files"][path.name]
    assert report["status"] == "error" and details["valid_records"] == 0
    message = details["errors"][0]["message"]
    assert "guardrails[0]" in message and field in message
    for preview in (True, False):
        with pytest.raises(lk.LivingKnowledgeError, match=field):
            lk.record_pitfall(tmp_path, **_PITFALL, dry_run=preview)
    assert path.read_bytes() == before
    assert not (path.parent / lk.PITFALLS_FILENAME).exists()


def test_supplementary_guardrail_unicode_round_trip(tmp_path):
    path = tmp_path / ".repobrain" / lk.GUARDRAILS_FILENAME
    rule = dict(id="check", matcher="regex", pattern="hello", message="你好 🌍")
    atomic_write_text(path, json.dumps({"schema_version": 2, "guardrails": [rule]}, ensure_ascii=True))
    lk.record_pitfall(tmp_path, **_PITFALL)
    assert lk.load_guardrails(tmp_path)[0]["message"] == rule["message"]
    assert lk.diagnose_living_knowledge(tmp_path)["files"][path.name]["valid_records"] == 1
    with pytest.raises(lk.LivingKnowledgeError, match="guardrail_message"):
        lk.record_pitfall(tmp_path, **_PITFALL, forbidden_regex="round", guardrail_message="\ud800")


@pytest.mark.parametrize("signal", [
    {"test_output": _FAILURE},
    {"review_comments": [{"id": 1, "path": "pay.py", "body": "Please fix rounding."}]},
])
def test_every_required_draft_field_is_checked_on_reimport(tmp_path, signal):
    row, = failure_signals.ingest_failure_signals(tmp_path, **signal, dry_run=False)
    path = tmp_path / ".repobrain" / failure_signals.DRAFTS_FILENAME
    for field in row.keys() - {"summary_status"}:
        damaged = {k: v for k, v in row.items() if k != field}
        atomic_write_text(path, "\n" + json.dumps(damaged) + "\n")
        before = path.read_bytes()
        with pytest.raises(lk.LivingKnowledgeError, match=r"pitfall_drafts.jsonl:2"):
            failure_signals.ingest_failure_signals(tmp_path, **signal, dry_run=False)
        assert path.read_bytes() == before


@pytest.mark.parametrize("blank", ["", " \t"])
@pytest.mark.parametrize("flag", ["question", "--workspace", "--profile", "--project", "--repo"])
def test_blank_ask_arguments_do_not_dispatch(tmp_path, monkeypatch, capsys, blank, flag):
    monkeypatch.chdir(tmp_path)
    backend = Mock()
    monkeypatch.setattr(entry, "_run_ask_pipeline", backend)
    args = [blank] if flag == "question" else ["find", flag, blank]
    with pytest.raises(SystemExit) as failure:
        entry.ask_main([*args, "--json"])
    assert failure.value.code and "empty" in json.loads(capsys.readouterr().err)["error"]
    backend.assert_not_called()


def test_ask_json_real_failure_and_noisy_success(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RB_HOST_RUNNER", "nonesuch")
    monkeypatch.setenv("RB_ASK_AUTO_REFRESH", "stale")
    with pytest.raises(SystemExit) as failure:
        entry.ask_main(["Where?", "--json"])
    captured = capsys.readouterr()
    assert failure.value.code == 1 and not captured.out
    error = json.loads(captured.err)
    assert "Unsupported RB_HOST_RUNNER" in error["error"]
    assert "refresh-needed" in error["diagnostics"]

    def answer(workspace, question):
        print("progress")
        print("warning", file=sys.stderr)
        return "answer"

    monkeypatch.setattr(entry, "_run_ask_pipeline", answer)
    entry.ask_main(["Where?", "--json"])
    captured = capsys.readouterr()
    assert json.loads(captured.out)["answer"] == "answer"
    assert "warning" in captured.err and "progress" in captured.err


@pytest.mark.parametrize("main", [entry.engine_main, entry.hub_main])
def test_module_dispatch_preserves_child_help_and_literals(main, monkeypatch, capsys):
    with pytest.raises(SystemExit) as help_exit:
        main(["context", "--help"])
    assert help_exit.value.code == 0 and "--anchor" in capsys.readouterr().out
    monkeypatch.setattr(entry, "_run_ask_pipeline", lambda root, question: question)
    for literal in ("--help", "-h", "--json", "--"):
        main(["ask", "--", literal])
        assert capsys.readouterr().out.strip() == literal


@pytest.mark.parametrize("existing", [True, False])
def test_single_workspace_must_be_a_directory(tmp_path, monkeypatch, capsys, existing):
    path = tmp_path / "invalid"
    if existing:
        path.touch()
    backend = Mock()
    monkeypatch.setattr(entry, "_run_ask_pipeline", backend)
    monkeypatch.setattr(entry, "_run_refresh_pipeline", backend)
    with pytest.raises(SystemExit):
        entry.ask_main(["find", "--workspace", str(path), "--json"])
    assert "directory" in json.loads(capsys.readouterr().err)["error"]
    with pytest.raises(SystemExit):
        entry.refresh_main(["--workspace", str(path)])
    assert "directory" in capsys.readouterr().err
    backend.assert_not_called()
    assert path.exists() is existing


@pytest.mark.parametrize("command,args", [
    (entry.ask_main, ["hello", "--json"]), (entry.refresh_main, ["--status"]),
    (entry.context_main, ["--task", "hello"]),
])
@pytest.mark.parametrize("invalid", ["~rb-v15-unknown-user/home", "", "   "])
def test_engine_path_errors_are_json(command, args, invalid, capsys):
    with pytest.raises(SystemExit) as failure:
        command([*args, "--workspace", invalid])
    captured = capsys.readouterr()
    assert failure.value.code and not captured.out and "Traceback" not in captured.err
    assert json.loads(captured.err)["error"]


@pytest.mark.parametrize("history", [
    "{}", "null", "[]", "[null]", "[", '[{"id":"baseline"}]',
    '[{"id":"baseline","content":"old","evidence_files":[null]}]',
    '[{"id":"baseline","content":"different","evidence_files":[]}]',
])
def test_broken_convention_history_preserves_both_files_and_does_not_checkpoint(tmp_path, history):
    from repobrain_engine.hub.contracts import ChangeRecord
    from repobrain_engine.hub.incremental_artifacts import IncrementalExecutionError, update_related_artifacts

    root = tmp_path / ".repobrain"
    markdown = root / "conventions.md"
    entries = root / "convention_entries.json"
    atomic_write_text(markdown, "# Old\n\nDo not round totals.\n")
    atomic_write_text(entries, history)
    before = markdown.read_bytes(), entries.read_bytes()
    change = ChangeRecord(change_type="modified", path="package.json")
    with pytest.raises(IncrementalExecutionError, match="convention_entries.json"):
        update_related_artifacts(tmp_path, {}, [change], ["conventions"])
    assert (markdown.read_bytes(), entries.read_bytes()) == before
    assert not (root / "artifact_progress.json").exists()


def test_incremental_conventions_bootstrap_and_valid_history(tmp_path):
    from repobrain_engine.hub.contracts import ChangeRecord
    from repobrain_engine.hub.incremental_artifacts import update_related_artifacts

    root = tmp_path / ".repobrain"
    markdown = root / "conventions.md"
    atomic_write_text(markdown, "# Old\n\nDo not round totals.\n")
    for path in ("package.json", "pyproject.toml"):
        (root / "artifact_progress.json").unlink(missing_ok=True)
        change = ChangeRecord(change_type="modified", path=path)
        update_related_artifacts(tmp_path, {}, [change], ["conventions"])
        assert "conventions" in json.loads((root / "artifact_progress.json").read_bytes())["completed"]
    text = markdown.read_text(encoding="utf-8")
    assert "Do not round totals." in text and "package.json" in text and "pyproject.toml" in text
    assert len(json.loads((root / "convention_entries.json").read_bytes())) == 3
