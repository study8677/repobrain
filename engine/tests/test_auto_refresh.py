"""User-facing refresh selection and generation integrity contracts."""
from __future__ import annotations

import json
import subprocess

import pytest

from repobrain_engine.config import reset_settings
from repobrain_engine.hub.contracts import RefreshStatus
from repobrain_engine.hub.incremental import build_workspace_snapshot
from repobrain_engine.hub.refresh_lifecycle import generation_config, load_baseline, save_recovery
from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
from repobrain_engine.hub.storage import (
    atomic_write_json, atomic_write_text, create_generation, knowledge_root,
    read_current_pointer,
)


@pytest.fixture
def project(tmp_path, monkeypatch, commit_workspace):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "service.py").write_text("def price():\n    return 10\n")
    commit_workspace(tmp_path)
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "trae-cli exec -o {output_file}")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    reset_settings()
    yield tmp_path
    reset_settings()


@pytest.fixture
def full_worker(monkeypatch):
    calls = []

    async def build(workspace, *, resume=False):
        calls.append((knowledge_root(workspace), resume))
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace, text=True).strip()
        snapshot = build_workspace_snapshot(workspace, head)
        for group in snapshot["groups"].values():
            atomic_write_text(knowledge_root(workspace) / group["artifact_path"], "# Complete source knowledge\n")
        atomic_write_text(knowledge_root(workspace) / "map.md", "# Complete module map\n")
        return RefreshStatus(refresh_run_id="test", overall_status="success", head_sha=head,
                             stages={"module_docs": "success"})

    monkeypatch.setattr("repobrain_engine.hub.refresh_pipeline._refresh_pipeline_into_generation", build)
    return calls


@pytest.mark.asyncio
async def test_first_build_then_noop_without_model(project, full_worker, monkeypatch):
    first = await refresh_pipeline(project)
    pointer = read_current_pointer(project)
    monkeypatch.setattr("repobrain_engine.hub.agents.create_model", lambda _: pytest.fail("no-op called a model"))
    second = await refresh_pipeline(project)
    assert first.mode == "full"
    assert second.mode == "noop"
    assert len(full_worker) == 1
    assert read_current_pointer(project) == pointer


@pytest.mark.asyncio
async def test_full_always_starts_new_generation(project, full_worker):
    await refresh_pipeline(project)
    pointer = read_current_pointer(project)
    forced = await refresh_pipeline(project, full=True)
    assert forced.mode == "full" and not forced.resumed
    assert len(full_worker) == 2 and full_worker[0][0] != full_worker[1][0]
    assert read_current_pointer(project) != pointer


@pytest.mark.asyncio
async def test_changed_commit_selects_incremental(project, full_worker, monkeypatch):
    await refresh_pipeline(project)
    (project / "src" / "service.py").write_text("def price():\n    return 12\n")
    subprocess.run(["git", "add", "src/service.py"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "修改价格"], cwd=project, check=True)
    calls = []

    async def incremental(workspace, *, config, baseline_pointer):
        calls.append(workspace)
        return RefreshStatus(refresh_run_id="incremental", overall_status="success", mode="incremental")

    monkeypatch.setattr("repobrain_engine.hub.incremental.incremental_refresh", incremental)
    result = await refresh_pipeline(project)
    assert result.mode == "incremental" and calls == [project]
    assert len(full_worker) == 1


@pytest.mark.asyncio
async def test_grouping_upgrade_rebuilds_after_readme_change(project, full_worker, monkeypatch):
    from repobrain_engine.hub import incremental, module_grouping

    # Reproduce the v1 layout: the tiny remainder joined the full 50-file group.
    for i in range(50):
        (project / "src" / f"part{i}.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "src"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "51 source files"], cwd=project, check=True)
    with monkeypatch.context() as old:
        old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v1")
        old.setattr(module_grouping, "MAX_FILES_PER_GROUP", 51)
        await refresh_pipeline(project)

    pointer = read_current_pointer(project)
    old_doc = knowledge_root(project) / "agents/src.md"
    original = old_doc.read_text(encoding="utf-8")
    assert (await incremental.incremental_refresh(project)).overall_status == "unresolved"

    (project / "README.md").write_text("# Project\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "docs only"], cwd=project, check=True)

    async def fail(workspace, *, resume=False):
        return RefreshStatus(refresh_run_id="failure", overall_status="partial")

    with monkeypatch.context() as failed:
        failed.setattr("repobrain_engine.hub.refresh_pipeline._refresh_pipeline_into_generation", fail)
        assert (await refresh_pipeline(project)).overall_status == "partial"
    assert read_current_pointer(project) == pointer
    assert old_doc.read_text(encoding="utf-8") == original

    result = await refresh_pipeline(project)
    assert result.mode == "full" and result.overall_status == "success"
    active, snapshot = load_baseline(project, generation_config())
    assert active == read_current_pointer(project)
    assert active != pointer
    paths = {group["artifact_path"] for group in snapshot["groups"].values()}
    assert paths == {"agents/src/src.md", "agents/src/misc.md"}
    for path in paths:
        assert (knowledge_root(project) / path).read_text(encoding="utf-8").strip()


@pytest.mark.asyncio
async def test_grouping_upgrade_recovers_kebab_case_source_at_same_head(project, full_worker, monkeypatch):
    from repobrain_engine.hub import incremental, module_grouping

    source = "src/user-service.js"
    bundle = "src/index-009ZE0m4.js"
    for path in (source, bundle):
        (project / path).write_text("export function run() { return 1; }\n", encoding="utf-8")
    subprocess.run(["git", "add", "src"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "JavaScript source and bundle"], cwd=project, check=True)
    head = incremental.get_head_sha(project)

    # Model the old v3 filter on the same committed tree. Only the model worker
    # is stubbed; generation selection, inventory and persistence are real.
    is_artifact = module_grouping._is_artifact
    with monkeypatch.context() as old:
        old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v3")
        old.setattr(module_grouping, "_is_artifact", lambda path: path.name == "user-service.js" or is_artifact(path))
        assert (await refresh_pipeline(project)).mode == "full"
        old_pointer, old_snapshot = load_baseline(project, generation_config(grouping_version="functional-groups-v3"))
        assert source not in old_snapshot["file_to_group"]
        assert bundle not in old_snapshot["file_to_group"]

    upgraded = await refresh_pipeline(project)
    assert upgraded.mode == "full" and upgraded.overall_status == "success"
    upgraded_pointer, upgraded_snapshot = load_baseline(project, generation_config())
    assert upgraded_pointer != old_pointer
    assert upgraded_pointer["head_sha"] == head == old_pointer["head_sha"]
    assert source in upgraded_snapshot["file_to_group"]
    assert bundle not in upgraded_snapshot["file_to_group"]
    assert (await refresh_pipeline(project)).mode == "noop"
    assert read_current_pointer(project) == upgraded_pointer
    assert len(full_worker) == 2

    assert (await refresh_pipeline(project, full=True)).mode == "full"
    _, cold_snapshot = load_baseline(project, generation_config())
    assert cold_snapshot["file_to_group"] == upgraded_snapshot["file_to_group"]
    assert cold_snapshot["group_hashes"] == upgraded_snapshot["group_hashes"]
    assert len(full_worker) == 3


@pytest.fixture
def no_semantic_impact(monkeypatch):
    from types import SimpleNamespace
    from agents import Runner
    from repobrain_engine.hub import agents, impact
    from repobrain_engine.hub.contracts import ImpactDecision, ImpactVerification

    async def plan(changes, candidates, model, **kwargs):
        return [ImpactDecision(group_id=c.group_id, decision="unaffected", reason="no semantic change")
                for c in candidates]

    async def verify(changes, candidates, decisions, model):
        return ImpactVerification(decisions=decisions, approved=True)

    async def analyze(*args, **kwargs):
        return SimpleNamespace(final_output="# Updated knowledge")

    monkeypatch.setattr(agents, "create_model", lambda _: "test-model")
    monkeypatch.setattr(impact, "run_impact_planner", plan)
    monkeypatch.setattr(impact, "run_impact_verifier", verify)
    monkeypatch.setattr(Runner, "run", analyze)


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [True, False])
async def test_refresh_rebuilds_relocated_group_documents(project, full_worker, no_semantic_impact, split):
    src = project / "src"
    (src / "service.py").unlink()
    for i in range(50 if split else 51):
        (src / f"part{i:02}.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "src"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=project, check=True)
    await refresh_pipeline(project)

    if split:
        (src / "part50.py").write_text("value = 1\n", encoding="utf-8")
    else:
        (src / "part50.py").unlink()
    subprocess.run(["git", "add", "src"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "change group layout"], cwd=project, check=True)

    assert (await refresh_pipeline(project)).overall_status == "success"
    _, snapshot = load_baseline(project, generation_config())
    paths = {g["artifact_path"] for g in snapshot["groups"].values()}
    expected = {"agents/src/src.md", "agents/src/misc.md"} if split else {"agents/src.md"}
    assert paths == expected
    root = knowledge_root(project)
    assert {p.relative_to(root).as_posix() for p in (root / "agents").rglob("*.md")} == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("missing", ["agents/src.md", "map.md"])
async def test_incomplete_incremental_generation_is_never_promoted(
    project, full_worker, no_semantic_impact, monkeypatch, resume, missing,
):
    from repobrain_engine.hub import incremental

    await refresh_pipeline(project)
    pointer = read_current_pointer(project)
    (project / "README.md").write_text("# New title\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "docs only"], cwd=project, check=True)

    def incomplete(workspace, *args):
        (knowledge_root(workspace) / missing).unlink()
        if resume:
            raise RuntimeError("interrupted")

    monkeypatch.setattr(incremental, "update_related_artifacts", incomplete)
    if resume:
        with pytest.raises(RuntimeError, match="interrupted"):
            await refresh_pipeline(project)
        monkeypatch.setattr(incremental, "update_related_artifacts", lambda *args: None)
    with pytest.raises(RuntimeError, match="Knowledge documents are missing"):
        await refresh_pipeline(project)
    assert read_current_pointer(project) == pointer
    assert load_baseline(project, generation_config())[0] == pointer


@pytest.mark.asyncio
async def test_legacy_scan_only_is_not_complete_baseline(project, full_worker):
    root = project / ".repobrain"
    root.mkdir()
    atomic_write_json(root / "status.json", {"overall_status": "success", "stages": {"module_docs": "skipped"}})
    atomic_write_text(root / "structure.md", "# Old scan\n")
    result = await refresh_pipeline(project)
    assert result.mode == "full" and len(full_worker) == 1
    assert (root / "structure.md").read_text() == "# Old scan\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["partial", "exception", "cancel"])
async def test_first_build_failure_is_automatically_resumed(project, full_worker, monkeypatch, failure):
    import asyncio
    from repobrain_engine.hub import refresh_pipeline as pipeline

    build = pipeline._refresh_pipeline_into_generation
    calls = []

    async def interrupt(workspace, *, resume=False):
        calls.append((knowledge_root(workspace), resume))
        if len(calls) == 1:
            atomic_write_json(knowledge_root(workspace) / "status.json", {
                "refresh_run_id": "interrupted", "overall_status": "partial",
            })
            if failure == "exception":
                raise RuntimeError("injected provider failure")
            if failure == "cancel":
                raise asyncio.CancelledError()
            return RefreshStatus(refresh_run_id="interrupted", overall_status="partial")
        return await build(workspace, resume=resume)

    monkeypatch.setattr(pipeline, "_refresh_pipeline_into_generation", interrupt)
    if failure == "partial":
        assert (await refresh_pipeline(project)).overall_status == "partial"
    else:
        with pytest.raises(RuntimeError if failure == "exception" else asyncio.CancelledError):
            await refresh_pipeline(project)
    assert read_current_pointer(project) is None
    assert (calls[0][0] / "resume.json").is_file()
    result = await refresh_pipeline(project)
    assert result.overall_status == "success" and result.resumed
    assert calls[1] == (calls[0][0], True)


@pytest.mark.asyncio
async def test_forced_rebuild_failure_keeps_old_active_generation(project, full_worker, monkeypatch):
    await refresh_pipeline(project)
    pointer = read_current_pointer(project)

    async def fail(workspace, *, resume=False):
        return RefreshStatus(refresh_run_id="failure", overall_status="partial")

    monkeypatch.setattr("repobrain_engine.hub.refresh_pipeline._refresh_pipeline_into_generation", fail)
    assert (await refresh_pipeline(project, full=True)).overall_status == "partial"
    assert read_current_pointer(project) == pointer


@pytest.mark.asyncio
@pytest.mark.parametrize("corruption", ["pointer", "snapshot", "status", "document", "config"])
async def test_damaged_baseline_requires_explicit_rebuild(project, full_worker, corruption):
    await refresh_pipeline(project)
    if corruption == "pointer":
        atomic_write_text(project / ".repobrain" / "current.json", "broken")
    elif corruption in {"snapshot", "status"}:
        atomic_write_text(knowledge_root(project) / f"{corruption}.json", "broken")
    elif corruption == "config":
        atomic_write_json(knowledge_root(project) / "refresh_config.json", {})
    else:
        snapshot = json.loads((knowledge_root(project) / "snapshot.json").read_text())
        (knowledge_root(project) / next(iter(snapshot["groups"].values()))["artifact_path"]).unlink()
    with pytest.raises(RuntimeError, match="rb-refresh --full"):
        await refresh_pipeline(project)
    assert len(full_worker) == 1
    assert (await refresh_pipeline(project, full=True)).overall_status == "success"


@pytest.mark.asyncio
async def test_config_change_rebuilds_and_does_not_resume_old_task(project, full_worker, monkeypatch):
    await refresh_pipeline(project)
    pointer = read_current_pointer(project)
    stale = create_generation(project, "unfinished", clone_active=False)
    save_recovery(stale, mode="full", target_head=pointer["head_sha"],
                  baseline_generation=pointer["generation"], config=generation_config())
    monkeypatch.setenv("RB_HOST_COMMAND", "trae-cli exec --color never -o {output_file}")
    reset_settings()
    result = await refresh_pipeline(project)
    assert result.mode == "full" and not result.resumed
    assert full_worker[-1][0] != stale


@pytest.mark.asyncio
async def test_changed_head_and_corrupt_recovery_records_are_not_reused(project, full_worker):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=project, text=True).strip()
    stale = create_generation(project, "stale", clone_active=False)
    save_recovery(stale, mode="full", target_head=head,
                  baseline_generation=None, config=generation_config())
    broken = create_generation(project, "z-broken", clone_active=False)
    atomic_write_text(broken / "resume.json", "broken")
    subprocess.run(["git", "commit", "--allow-empty", "-qm", "新版本"], cwd=project, check=True)
    result = await refresh_pipeline(project)
    assert not result.resumed and full_worker[-1][0] not in {stale, broken}


@pytest.mark.asyncio
async def test_source_changes_during_refresh_invalidate_candidate(project, full_worker, monkeypatch):
    await refresh_pipeline(project)
    pointer = read_current_pointer(project)
    from repobrain_engine.hub import refresh_pipeline as pipeline
    build = pipeline._refresh_pipeline_into_generation

    async def change_source(workspace, *, resume=False):
        status = await build(workspace, resume=resume)
        (workspace / "src" / "service.py").write_text("uncommitted edit\n")
        return status

    monkeypatch.setattr(pipeline, "_refresh_pipeline_into_generation", change_source)
    with pytest.raises(RuntimeError, match="clean worktree"):
        await refresh_pipeline(project, full=True)
    assert read_current_pointer(project) == pointer
    recovery = json.loads((full_worker[-1][0] / "resume.json").read_text())
    assert recovery["invalidated"] is True


@pytest.mark.asyncio
async def test_old_python_arguments_are_rejected(project):
    for kwargs in ({"quick": True}, {"failed_only": True}):
        with pytest.raises(TypeError):
            await refresh_pipeline(project, **kwargs)


def test_credentials_are_not_persisted_in_recovery_metadata(project, monkeypatch):
    monkeypatch.setenv("RB_HOST_COMMAND", "trae-cli exec --token private-test-token")
    reset_settings()
    assert "private-test-token" not in json.dumps(generation_config())


@pytest.mark.asyncio
async def test_root_level_code_full_build_has_valid_incremental_baseline(project, monkeypatch):
    from types import SimpleNamespace
    from agents import Runner
    from repobrain_engine.hub import agents

    (project / "entry.py").write_text("def main():\n    return 42\n")
    subprocess.run(["git", "add", "entry.py"], cwd=project, check=True)
    subprocess.run(["git", "commit", "-qm", "添加根目录入口"], cwd=project, check=True)
    monkeypatch.setattr(agents, "create_model", lambda _: "test-model")
    calls = []

    async def analyze(agent, *args, **kwargs):
        calls.append(agent.name)
        if agent.name == "RefreshGitAgent":
            atomic_write_text(knowledge_root(project) / "modules/_git_insights.md", "# Git history\n")
        return SimpleNamespace(final_output="# Source knowledge\n")

    monkeypatch.setattr(Runner, "run", analyze)

    assert (await refresh_pipeline(project)).overall_status == "success"
    snapshot = json.loads((knowledge_root(project) / "snapshot.json").read_text())
    assert any(group["module"] == "__workspace_root__" for group in snapshot["groups"].values())
    for group in snapshot["groups"].values():
        assert (knowledge_root(project) / group["artifact_path"]).is_file()
    call_count = len(calls)
    assert (await refresh_pipeline(project)).mode == "noop"
    assert len(calls) == call_count


@pytest.mark.asyncio
async def test_full_refresh_rejects_colliding_module_docs_before_writing(project, monkeypatch):
    from types import SimpleNamespace

    from agents import Runner

    from repobrain_engine.hub import agents
    from repobrain_engine.hub._utils import run_git
    from repobrain_engine.hub.refresh_result import format_refresh_result

    for module in ("用户", "订单"):
        (project / module).mkdir()
        (project / module / "service.py").write_text("def service():\n    return 1\n", encoding="utf-8")
    run_git(["add", "."], cwd=project).check_returncode()
    run_git(["commit", "-qm", "Add modules with colliding document paths"], cwd=project).check_returncode()
    monkeypatch.setattr(agents, "create_model", lambda _: "test-model")
    called_agents = []

    async def analyze(agent, *args, **kwargs):
        called_agents.append(agent.name)
        if agent.name == "RefreshGitAgent":
            atomic_write_text(knowledge_root(project) / "modules/_git_insights.md", "# Git history\n")
        return SimpleNamespace(final_output="# Source knowledge\n")

    monkeypatch.setattr(Runner, "run", analyze)

    status = await refresh_pipeline(project, full=True)

    assert status.overall_status == status.stages["module_docs"] == "failed"
    assert status.exit_code != 0
    message = format_refresh_result(status)
    assert all(value in message for value in ("用户", "订单", "agents/group.md"))
    assert not any(name.startswith("RefreshModule_") for name in called_agents)
    assert not list((project / ".repobrain" / "generations").glob("*/agents/**/*.md"))
    assert read_current_pointer(project) is None


@pytest.mark.asyncio
async def test_compact_refresh_keeps_full_text_and_skips_map_call(project, monkeypatch):
    from types import SimpleNamespace

    from agents import Runner
    from repobrain_engine.hub import agents

    calls = []
    summary = "Calculate a price with price()."
    document = summary + "\n\n" + "Details. " * 500 + "End of document."

    async def analyze(agent, *args, **kwargs):
        calls.append(agent.name)
        if agent.name.startswith("RefreshModule_"):
            assert "800 characters" in agent.instructions
            assert "def price()" in agent.instructions
            return SimpleNamespace(final_output=document)
        return SimpleNamespace(final_output="Repository conventions.")

    monkeypatch.setenv("RB_MODULE_DOC_TARGET_CHARS", "800")
    reset_settings()
    monkeypatch.setattr(Runner, "run", analyze)
    result = await refresh_pipeline(project)
    assert result.overall_status == "success"
    assert result.stages["module_registry"] == "success"
    assert "MapAgent" not in calls
    assert not result.warnings
    root = knowledge_root(project)
    assert (root / "agents/src.md").read_text(encoding="utf-8") == document
    assert summary in (root / "map.md").read_text(encoding="utf-8")
    assert json.loads((root / "module_registry.json").read_text())[0]["status"] == "success"
    assert (await refresh_pipeline(project)).mode == "noop"

    # An edit to the instructions also invalidates compact refresh reuse.
    monkeypatch.setattr(agents, "_COMPACT_MODULE_TEMPLATE", agents._COMPACT_MODULE_TEMPLATE + "\n")
    assert load_baseline(project, generation_config()) == (None, None)


@pytest.mark.asyncio
async def test_compact_target_is_scoped_and_controls_resume(project, full_worker):
    from repobrain_engine.config import use_workspace_settings

    default = generation_config()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=project, text=True).strip()
    other = project.parent / "other-settings"
    other.mkdir()
    (other / ".env").write_text("RB_MODULE_DOC_TARGET_CHARS=4000\n", encoding="utf-8")
    with use_workspace_settings(other):
        compact = generation_config()
    assert compact != default
    assert generation_config() == default
    pending = create_generation(project, "compact", clone_active=False)
    save_recovery(pending, mode="full", target_head=head, baseline_generation=None, config=compact)
    result = await refresh_pipeline(project)
    assert not result.resumed
    assert full_worker[-1][0] != pending
