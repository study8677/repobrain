"""Regression tests for refresh parallel stages, telemetry, grouping limits, and fast ask_tools."""
from __future__ import annotations

import asyncio
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from repobrain_engine.hub import ask_tools, refresh_pipeline as refresh_mod
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.contracts import RefreshStatus, TokenUsage
from repobrain_engine.hub.module_grouping import MAX_FILES_PER_GROUP, group_files, load_module_files
from repobrain_engine.hub.refresh_result import format_refresh_result
from repobrain_engine.hub.scanner import ScanReport


def _usage_result(text: str, *, inp: int, out: int) -> types.SimpleNamespace:
    usage = types.SimpleNamespace(
        requests=1,
        input_tokens=inp,
        output_tokens=out,
        total_tokens=inp + out,
    )
    return types.SimpleNamespace(
        final_output=text,
        raw_responses=[types.SimpleNamespace(usage=usage)],
    )


@pytest.mark.asyncio
async def test_refresh_runs_independent_stages_in_parallel_and_records_telemetry(
    tmp_path,
    monkeypatch,
) -> None:
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import agents as agents_mod
    from repobrain_engine.hub import scanner

    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("RB_REFRESH_RETRY_COUNT", "0")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    reset_settings()

    group = types.SimpleNamespace(
        name="core",
        files=[types.SimpleNamespace(rel_path="src/a.py", content="x = 1\n", language="Python")],
    )
    module_entries = [("src", [("core", group, types.SimpleNamespace(name="RefreshModule_src_core"))])]

    monkeypatch.setattr(agents_mod, "create_model", lambda settings: "test-model")
    monkeypatch.setattr(agents_mod, "build_refresh_agent", lambda model: types.SimpleNamespace(name="Conventions"))
    monkeypatch.setattr(agents_mod, "build_refresh_git_agent", lambda model, ws: types.SimpleNamespace(name="Git"))
    monkeypatch.setattr(agents_mod, "build_refresh_module_swarm_v2", lambda model, ws: module_entries)
    monkeypatch.setattr(scanner, "detect_modules", lambda ws: ["src"])
    monkeypatch.setattr(scanner, "resolve_module_path", lambda ws, mod: ws / mod)
    monkeypatch.setattr(scanner, "full_scan", lambda ws: ScanReport(root=ws))
    monkeypatch.setattr(scanner, "extract_structure", lambda ws: "# Structure\n")
    monkeypatch.setattr(scanner, "build_knowledge_graph", lambda ws, rep: {})
    monkeypatch.setattr(scanner, "render_knowledge_graph_markdown", lambda g: "# Graph\n")
    monkeypatch.setattr(scanner, "render_knowledge_graph_mermaid", lambda g: "graph TD\n")
    monkeypatch.setattr(refresh_mod, "_get_head_sha", lambda ws: "head-telemetry")
    monkeypatch.setattr(refresh_mod, "_build_module_registry_entries", lambda *args: [])

    async def fake_map(*args, **kwargs):
        return "# Map\n"

    monkeypatch.setattr(refresh_mod, "_generate_map_md", fake_map)

    active_stage_agents: set[str] = set()
    saw_module_and_git_overlap = False

    async def fake_run(agent, *args, **kwargs):
        nonlocal saw_module_and_git_overlap
        active_stage_agents.add(agent.name)
        if {"RefreshModule_src_core", "Git"}.issubset(active_stage_agents):
            saw_module_and_git_overlap = True
        await asyncio.sleep(0.03)
        if {"RefreshModule_src_core", "Git"}.issubset(active_stage_agents):
            saw_module_and_git_overlap = True
        active_stage_agents.discard(agent.name)
        if agent.name == "Git":
            (tmp_path / ".repobrain/modules/_git_insights.md").write_text("# Git\n", encoding="utf-8")
            return _usage_result("# Git\n", inp=30, out=20)
        if agent.name == "Conventions":
            return _usage_result("# Conventions\n", inp=100, out=50)
        return _usage_result("# Module doc\n", inp=200, out=80)

    mock_agents_module = MagicMock()
    mock_agents_module.Runner.run = AsyncMock(side_effect=fake_run)
    mock_agents_module.Agent = MagicMock()
    mock_agents_module.set_tracing_disabled = MagicMock()

    with patch.dict("sys.modules", {"agents": mock_agents_module}):
        status = await refresh_mod._refresh_pipeline_into_generation(tmp_path)

    assert status.overall_status == "success"
    assert saw_module_and_git_overlap is True
    assert status.duration_seconds > 0
    assert {"scan", "conventions", "structure", "knowledge_graph", "indexes", "module_docs", "git_insights", "module_registry"} <= set(status.stage_durations_seconds)
    assert status.token_usage.input_tokens == 330
    assert status.token_usage.output_tokens == 150
    assert status.token_usage.total_tokens == 480
    assert status.token_usage.requests == 3
    assert status.stage_token_usage["module_docs"].total_tokens == 280

    status.mode = "full"
    formatted = format_refresh_result(status)
    assert "480 tokens" in formatted


def test_small_files_under_new_limit_stay_in_single_group(tmp_path) -> None:
    assert MAX_FILES_PER_GROUP >= 50
    mod_dir = tmp_path / "pkg"
    mod_dir.mkdir()
    for i in range(30):
        (mod_dir / f"util_{i}.py").write_text(f"def helper_{i}():\n    return {i}\n", encoding="utf-8")

    files = load_module_files(mod_dir, tmp_path)
    groups = group_files(files, tmp_path)
    assert len(groups) == 1
    assert len(groups[0].files) == 30


def test_search_code_works_across_git_grep_and_python_fallback_and_skips_binary(tmp_path, monkeypatch) -> None:
    run_git(["init"], cwd=tmp_path)
    run_git(["config", "user.email", "test@example.com"], cwd=tmp_path)
    run_git(["config", "user.name", "Test"], cwd=tmp_path)
    (tmp_path / ".gitignore").write_text("generated.py\n", encoding="utf-8")
    (tmp_path / "src.py").write_text("def needle_fn(x):\n    value = 42\n    text = 'ddd'\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "generated.py").write_text("def needle_generated():\n    return 99\n", encoding="utf-8")
    (tmp_path / "many.txt").write_text("\n".join(f"bulk_hit_{i}" for i in range(120)) + "\n", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"\x00\x01needle_fn\x00\x02")
    nm = tmp_path / "node_modules" / "pkg"
    nm.mkdir(parents=True)
    (nm / "skip.py").write_text("needle_fn = 1\n", encoding="utf-8")
    run_git(["add", "src.py", ".gitignore"], cwd=tmp_path)

    tools = ask_tools.create_ask_tools(tmp_path)

    # 0. Default path (rg when available) excludes node_modules, searches ignored source,
    #    and supports Python lookahead regexes via fallback.
    rg_filtered = tools["search_code"]("needle_fn", "*.py")
    assert "src.py:1:" in rg_filtered
    assert "node_modules" not in rg_filtered
    assert "generated.py:1:" in tools["search_code"]("needle_generated", "*.py")
    lookahead_res = tools["search_code"]("needle_(?=fn)", "*.py")
    assert "src.py:1:" in lookahead_res

    # 1. Force git grep path (disable rg only, keep git).
    orig_which = ask_tools.shutil.which
    monkeypatch.setattr(ask_tools.shutil, "which", lambda cmd: None if cmd == "rg" else orig_which(cmd))
    git_res = tools["search_code"]("needle_fn", "*.py")
    assert "src.py:1:" in git_res
    assert "bin.dat" not in git_res
    assert "node_modules" not in git_res
    # Ignored source files remain searchable without ripgrep.
    assert "generated.py:1:" in tools["search_code"]("needle_generated", "*.py")
    # Python regex escapes like \d+ must match digits (42), not literal 'd' ('ddd').
    digit_res = tools["search_code"](r"\d+", "src.py")
    assert "value = 42" in digit_res
    assert "'ddd'" not in digit_res
    git_lookahead = tools["search_code"]("needle_(?=fn)", "*.py")
    assert "src.py:1:" in git_lookahead
    # Streaming cap stops cleanly at _MAX_SEARCH_RESULTS (50).
    bulk_res = tools["search_code"]("bulk_hit_", "many.txt")
    assert bulk_res.startswith("Found 50 result(s):")

    # 2. Invalid regex literal fallback works cleanly.
    literal_res = tools["search_code"]("needle_fn(", "*.py")
    assert "src.py:1:" in literal_res

    # 3. Force Python fallback path (disable rg and git grep).
    monkeypatch.setattr(ask_tools, "_search_with_git_grep", lambda *a, **kw: None)
    py_res = tools["search_code"]("needle_fn")
    assert "src.py:1:" in py_res
    assert "bin.dat" not in py_res
    assert "node_modules" not in py_res


def test_format_refresh_result_omits_zero_metrics() -> None:
    status = RefreshStatus(refresh_run_id="r1", overall_status="success", mode="full")
    assert format_refresh_result(status) == "Knowledge base updated: Full build completed."
    status.duration_seconds = 12.3
    status.token_usage = TokenUsage(requests=2, input_tokens=100, output_tokens=50, total_tokens=150)
    rendered = format_refresh_result(status)
    assert "12.3s" in rendered and "150 tokens" in rendered
