"""End-to-end checks for workspace pinning and MCP request isolation."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from repobrain_engine._cli_entry import context_main
from repobrain_engine.config import active_workspace_root, get_settings
from repobrain_engine.hub import mcp_server, pipeline
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import (
    atomic_write_json,
    atomic_write_text,
    read_current_pointer,
)


def _project(root: Path, name: str) -> Path:
    project = root / name
    project.mkdir()
    atomic_write_text(project / "app.py", f"def get_origin():\n    return '{name}'\n")
    for args in [
        ["init", "-q"],
        ["add", "app.py"],
        ["-c", "user.name=Test", "-c", "user.email=test@example.org",
         "-c", "commit.gpgsign=false", "commit", "-qm", "initialize"],
    ]:
        run_git(args, cwd=project).check_returncode()
    return project


@asynccontextmanager
async def _session(tmp_path: Path, *args: str, roots, workspace_env: str = ""):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "repobrain_engine.hub.mcp_server", *args],
        cwd=tmp_path,
        env={
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
            "WORKSPACE_PATH": workspace_env,
            "CLAUDE_PLUGIN_DATA_DIR": str(tmp_path / "logs"),
            "RB_REFRESH_SCAN_ONLY": "1",
            "RB_ASK_RETRIEVAL_FIRST": "2",
            # Any attempt to start a runner will fail without calling a model.
            "RB_HOST_RUNNER": "generic",
            "RB_HOST_COMMAND": "",
        },
    )
    async with (
        stdio_client(params) as streams,
        ClientSession(*streams, list_roots_callback=roots) as client,
    ):
        await client.initialize()
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", ["workspace", "environment"])
async def test_pinned_ask_and_stdio_refresh_ignore_first_client_root(tmp_path, pin):
    web = _project(tmp_path, "web")
    api = _project(tmp_path, "api")
    calls = []

    async def roots(_ctx):
        calls.append(True)
        return types.ListRootsResult(roots=[types.Root(uri=p.as_uri()) for p in (web, api)])

    args = ["--workspace", str(api)] if pin == "workspace" else []
    env = str(web if pin == "workspace" else api)
    async with _session(tmp_path, *args, roots=roots, workspace_env=env) as client:
        result = await client.call_tool("refresh_project", {})
        assert not result.isError and "Full build completed" in result.content[0].text
        answer = await client.call_tool("ask_project", {"question": "谁调用了get_origin函数？"})
        assert "return 'api'" in answer.content[0].text
    assert read_current_pointer(api) is not None
    assert not (web / ".repobrain").exists()
    assert not calls


@pytest.mark.asyncio
async def test_implicit_ambiguity_does_not_bind_or_reuse_a_previous_root(tmp_path):
    web = _project(tmp_path, "web")
    api = _project(tmp_path, "api with spaces")
    selection = [web, api]

    async def roots(_ctx):
        return types.ListRootsResult(roots=[types.Root(uri=p.as_uri()) for p in selection])

    async with _session(tmp_path, roots=roots) as client:
        for name, args in (("refresh_project", {}), ("ask_project", {"question": "get_origin"})):
            result = await client.call_tool(name, args)
            assert result.isError
            assert "Ambiguous MCP roots" in result.content[0].text
        for root in (api, web):
            selection[:] = [root]
            result = await client.call_tool("ask_project", {"question": "get_origin"})
            assert f"return '{root.name}'" in result.content[0].text

    assert not (api / ".repobrain").exists()
    assert not (web / ".repobrain").exists()


@pytest.mark.asyncio
async def test_get_context_follows_the_currently_selected_root(tmp_path):
    web = _project(tmp_path, "web")
    api = _project(tmp_path, "api with spaces")
    selection = [web, api]

    async def roots(_ctx):
        return types.ListRootsResult(roots=[types.Root(uri=p.as_uri()) for p in selection])

    async with _session(tmp_path, roots=roots) as client:
        result = await client.call_tool("get_context", {"anchors": ["get_origin"]})
        assert result.isError
        assert "Ambiguous MCP roots" in result.content[0].text
        for root, other in ((api, web), (web, api), (api, web)):
            selection[:] = [root]
            result = await client.call_tool("get_context", {"anchors": ["get_origin"]})
            assert not result.isError
            evidence = result.content[0].text
            assert f"return '{root.name}'" in evidence
            assert f"return '{other.name}'" not in evidence

    assert not (api / ".repobrain").exists()
    assert not (web / ".repobrain").exists()


def _server(tmp_path: Path, monkeypatch, **kwargs):
    servers = []
    monkeypatch.setenv("CLAUDE_PLUGIN_DATA_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(mcp_server.RepoBrainMCP, "run", lambda self, **kw: servers.append(self))
    mcp_server.serve(tmp_path, **kwargs)
    return servers[0]


@pytest.mark.asyncio
async def test_concurrent_mcp_projects_use_isolated_env_files_and_tool_roots(tmp_path, monkeypatch):
    monkeypatch.delenv("RB_HOST_MODEL", raising=False)
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    api, web = tmp_path / "api", tmp_path / "web"
    for p in (api, web):
        atomic_write_text(p / ".env", f"RB_HOST_MODEL={p.name}\nPROJECT_ROOT=wrong\n")
    servers = [_server(p, monkeypatch) for p in (api, web)]

    async def echo_settings(workspace, question):
        await asyncio.sleep(0)
        return (workspace, get_settings().RB_HOST_MODEL,
                await asyncio.to_thread(active_workspace_root), os.environ["WORKSPACE_PATH"])

    monkeypatch.setattr(pipeline, "ask_pipeline", echo_settings)
    results = await asyncio.gather(*[
        s._tool_manager.get_tool("ask_project").fn("test", None) for s in servers
    ])
    assert results == [(p, p.name, p.resolve(), str(tmp_path)) for p in (api, web)]
    assert active_workspace_root() == tmp_path.resolve()


@pytest.mark.asyncio
async def test_manifest_mode_binds_get_context_to_server_manifest(tmp_path):
    web, api = _project(tmp_path, "web"), _project(tmp_path, "api")
    manifest = tmp_path / "shop.json"
    atomic_write_json(manifest, {
        "project": "shop",
        "members": [{"id": p.name, "root": p.name} for p in [web, api]],
    })
    async with _session(tmp_path, "--project", str(manifest), roots=None) as client:
        tools = (await client.list_tools()).tools
        assert [t.name for t in tools] == ["get_context"]
        description = tools[0].description or ""
        assert "instead of task keywords" in description
        assert "repo:path" in description
        assert "512 to 100000 JSON characters" in description
        assert 'Search: {"anchors": ["get_origin"], "files": ["api:app.py"]}' in description
        assert 'Expand: {"expand": ["<returned ref>"], "repos": ["api"]}' in description
        assert "Do not include task, anchors, files or impact" in description
        schema = tools[0].inputSchema
        assert not {"project", "workspace"} & schema["properties"].keys()
        assert schema["additionalProperties"] is False
        for key in ("project", "workspace"):
            result = await client.call_tool("get_context", {key: str(tmp_path.parent)})
            assert result.isError

        result = await client.call_tool("get_context", {"anchors": ["get_origin"]})
        assert not result.isError, result.content
        hits = result.structuredContent["evidence"]
        assert {h["repo"] for h in hits} == {"web", "api"}
        ref = next(h["ref"] for h in hits if h["repo"] == "api")
        expanded = await client.call_tool("get_context", {"expand": [ref], "repos": ["api"]})
        assert not expanded.isError, expanded.content
        assert {h["repo"] for h in expanded.structuredContent["evidence"]} == {"api"}
    assert all(not (p / ".repobrain").exists() for p in (web, api))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repos", "budget"),
    [(["web", "api"], 6000), (["api"], 6000), (["web", "api"], 512)],
    ids=["all-members", "one-member", "character-budget"],
)
async def test_manifest_cli_and_mcp_return_the_same_evidence(tmp_path, capsys, repos, budget):
    projects = [_project(tmp_path, name) for name in ("web", "api")]
    manifest = tmp_path / "shop.json"
    atomic_write_json(manifest, {
        "project": "shop",
        "members": [{"id": p.name, "root": p.name} for p in projects],
    })

    argv = ["--project", str(manifest), "--anchor", "get_origin", "--budget", str(budget)]
    for repo in repos:
        argv.extend(("--repo", repo))
    context_main(argv)
    output = capsys.readouterr().out.rstrip("\n")
    assert len(output) <= budget
    cli = json.loads(output)

    async with _session(tmp_path, "--project", str(manifest), roots=None) as client:
        result = await client.call_tool("get_context", {
            "anchors": ["get_origin"],
            "repos": repos,
            "budget": budget,
        })
    assert not result.isError, result.content
    assert cli == result.structuredContent

    if budget == 512:
        assert cli["omitted"] > 0
    else:
        assert {hit["repo"] for hit in cli["evidence"]} == set(repos)
        assert all(hit["path"] == "app.py" and hit["ref"] for hit in cli["evidence"])
    assert not list(tmp_path.rglob(".repobrain"))


@pytest.mark.asyncio
async def test_v2_stdio_lookup_matches_cli_and_retains_missing_member(tmp_path, capsys):
    _project(tmp_path, "web")
    manifest = tmp_path / "shop.json"
    atomic_write_json(manifest, {"project": "shop", "members": [
        {"id": "web", "root": "web"}, {"id": "unavailable", "root": "missing"},
    ]})
    with pytest.raises(SystemExit) as exc:
        context_main(["get_origin", "--project", str(manifest)])
    assert exc.value.code == 3
    expected = json.loads(capsys.readouterr().out)
    async with _session(tmp_path, "--project", str(manifest), roots=None) as client:
        result = await client.call_tool("get_context", {"task":"get_origin", "schema":"context.v2"})
        assert not result.isError and result.structuredContent == expected
        assert expected["coverage"]["inspected"] == 1 and expected["partial"]
        assert [t.name for t in (await client.list_tools()).tools] == ["get_context"]


@pytest.mark.asyncio
async def test_get_context_does_not_discover_manifests_or_widen_pinned_subdirectories(tmp_path):
    web = _project(tmp_path, "web")
    nested = _project(web, "child")
    atomic_write_json(web / ".repobrain" / "project.json", {
        "project": "hidden", "members": [{"id": "child", "root": nested.name}],
    })
    async with _session(tmp_path, "--workspace", str(web), roots=None) as client:
        result = await client.call_tool("get_context", {"anchors": ["get_origin"]})
        assert not result.isError, result.content
        assert {r["id"] for r in result.structuredContent["repos"]} == {"web"}

    subdir = web / "subdir"
    subdir.mkdir()
    async with _session(tmp_path, "--workspace", str(subdir), roots=None) as client:
        result = await client.call_tool("get_context", {"anchors": ["get_origin"]})
        assert result.isError
        assert "checkout root" in result.content[0].text


def test_git_helpers_detach_stdin_from_mcp_stdio(tmp_path, monkeypatch):
    """Git subprocesses spawned under rb-mcp must never inherit stdin."""
    from repobrain_engine.hub import _utils, incremental

    recorded_stdin: list[object] = []

    def fake_run(cmd, **kwargs):
        recorded_stdin.append(kwargs.get("stdin"))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _utils.run_git(["status"], cwd=tmp_path)
    incremental._run_git(tmp_path, ["status"])
    assert recorded_stdin == [subprocess.DEVNULL, subprocess.DEVNULL]


@pytest.mark.asyncio
async def test_scan_only_refresh_does_not_write_to_stdout(tmp_path, monkeypatch, capsys):
    """refresh_pipeline must keep stdout clean for MCP JSON-RPC framing."""
    api = _project(tmp_path, "api")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "")

    status = await pipeline.refresh_pipeline(api, full=True)
    captured = capsys.readouterr()
    assert status.overall_status == "success"
    assert captured.out == ""
    assert "Refresh status: success" in captured.err


def test_help_explains_workspace_resolution(monkeypatch, capsys):
    """--help states the real precedence, upward discovery and client roots."""
    monkeypatch.setattr(sys, "argv", ["rb-mcp", "--help"])

    with pytest.raises(SystemExit) as exit_info:
        mcp_server.main()

    assert exit_info.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert (
        "Resolution order: this flag, WORKSPACE_PATH, the nearest parent of the "
        "current directory containing .env or .git, then the current directory."
    ) in text
    assert "may use the single root the MCP client offers" in text
    assert "Use this flag or --project when discovery picks the wrong checkout." in text
    assert "Its directory becomes the workspace" in text

