"""Exercise the real refresh lifecycle using local Git and an offline model boundary."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from repobrain_engine.config import reset_settings
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
from repobrain_engine.hub.refresh_result import format_refresh_result
from repobrain_engine.hub.storage import (
    atomic_write_text,
    knowledge_root,
    read_current_pointer,
)


@pytest.fixture
def workspace(tmp_path, commit_workspace, monkeypatch):
    from agents import Runner
    from repobrain_engine.hub import agents

    atomic_write_text(tmp_path / "src/service.py", "def price(): return 1\n")
    commit_workspace(tmp_path)
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    monkeypatch.setenv("RB_CONTEXT_FACTS", "0")
    monkeypatch.setenv("RB_REFRESH_RETRY_COUNT", "0")
    monkeypatch.setenv("RB_REFRESH_RETRY_DELAY", "0")
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    monkeypatch.setenv("OPENAI_API_KEY", "offline")
    monkeypatch.setenv("RB_HOST_RUNNER", "")
    reset_settings()
    monkeypatch.setattr(agents, "create_model", lambda _: "test-model")
    current = SimpleNamespace(
        root=tmp_path,
        calls=[],
        doc="# Price\n",
        conventions="# Conventions",
        errors=[],
        changed=True,
        prompts=[],
        review={"supported": [0], "rejected": []},
    )

    async def run(agent, prompt, **kwargs):
        current.calls.append(agent.name)
        current.prompts.append(prompt)
        output = current.conventions
        if agent.name == "RefreshGitAgent":
            atomic_write_text(knowledge_root(tmp_path) / "modules/_git_insights.md", "# Git")
        elif agent.name.startswith("RefreshModule_"):
            if current.errors:
                raise current.errors.pop(0)
            output = current.doc
        elif agent.name == "ClaimReviewer":
            assert "price" in prompt
            output = json.dumps(current.review)
        elif agent.name == "ImpactPlanner":
            groups = json.loads(prompt)["candidates"]
            output = json.dumps(
                {
                    "decisions": [
                        {
                            "group_id": row["group_id"],
                            "decision": "affected" if current.changed else "unaffected",
                            "reason": "direct",
                            "evidence": ["service.py"],
                            "impact_path": ["diff", row["group_id"]],
                        }
                        for row in groups
                    ]
                }
            )
        elif agent.name == "ImpactVerifier":
            output = json.dumps(
                {
                    "decisions": json.loads(prompt)["proposed_decisions"],
                    "approved": True,
                }
            )
        usage = SimpleNamespace(requests=1, input_tokens=8, output_tokens=2, total_tokens=10)
        return SimpleNamespace(final_output=output, raw_responses=[SimpleNamespace(usage=usage)])

    monkeypatch.setattr(Runner, "run", run)
    yield current
    reset_settings()


def _candidate(root: Path) -> Path:
    (pending,) = (root / ".repobrain/generations").glob("*/resume.json")
    return pending.parent


async def _change(workspace):
    root = workspace.root
    assert (await refresh_pipeline(root)).overall_status == "success"
    atomic_write_text(root / "src/service.py", "def price(): return 2\n")
    run_git(["commit", "-am", "change"], cwd=root).check_returncode()
    workspace.calls.clear()
    return read_current_pointer(root)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["doc", "conventions"])
@pytest.mark.parametrize("output", [None, " \n", {"wrong": "type"}])
async def test_required_text_is_validated_before_promotion(workspace, field, output):
    setattr(workspace, field, output)
    status = await refresh_pipeline(workspace.root)
    assert status.overall_status == "failed"
    assert status.stages["module_docs" if field == "doc" else "conventions"] == "failed"
    failed = _candidate(workspace.root)
    assert not (failed / ("agents/src.md" if field == "doc" else "conventions.md")).exists()
    assert not (failed / ".last_refresh_sha").exists()
    assert read_current_pointer(workspace.root) is None


@pytest.mark.asyncio
async def test_default_map_is_rendered_once_and_retries_are_metered(workspace, monkeypatch, capsys):
    marker = "synthetic-credential-value"
    workspace.errors = [RuntimeError("503 Authorization: Bearer " + marker)]
    monkeypatch.setenv("RB_REFRESH_RETRY_COUNT", "1")
    result = await refresh_pipeline(workspace.root)
    assert result.overall_status == "success"
    assert "MapAgent" not in workspace.calls
    assert result.token_usage.attempts == len(workspace.calls) == 4
    assert result.token_usage.requests == 3 and result.token_usage.total_tokens == 30
    assert result.token_usage.unmetered_attempts == 1
    assert result.stage_token_usage["module_docs"].attempts == 2
    assert marker not in capsys.readouterr().err
    location = knowledge_root(workspace.root)
    assert "Price" in (location / "map.md").read_text(encoding="utf-8")
    entries = json.loads((location / "map_entries.json").read_text(encoding="utf-8"))
    assert [row["summary"] for row in entries] == ["Price"]


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [False, True])
async def test_scan_only_env_cannot_displace_full_knowledge(workspace, monkeypatch, full):
    root = workspace.root
    assert (await refresh_pipeline(root)).overall_status == "success"
    pointer = read_current_pointer(root)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    reset_settings()
    with pytest.raises(ValueError, match="Refusing scan-only"):
        await refresh_pipeline(root, full=full)
    assert read_current_pointer(root) == pointer


@pytest.mark.asyncio
async def test_refresh_never_persists_or_renders_raw_provider_error(workspace):
    marker = "synthetic-private-marker"
    workspace.errors = [RuntimeError("Authorization: Bearer " + marker)]
    status = await refresh_pipeline(workspace.root)
    assert status.overall_status == "failed"
    for data in (
        format_refresh_result(status),
        (_candidate(workspace.root) / "status.json").read_text(),
    ):
        assert marker not in data
        assert "module_docs" in data and "<redacted>" in data


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["empty", "model", "write", "cancel"])
async def test_incremental_failure_records_and_recovery_agree(workspace, monkeypatch, failure):
    root = workspace.root
    pointer = await _change(workspace)
    marker = "synthetic-private-marker"
    if failure == "empty":
        workspace.doc = None
    elif failure == "model":
        workspace.errors = [RuntimeError("Authorization: Bearer " + marker)]
    elif failure == "cancel":
        workspace.errors = [asyncio.CancelledError()]
    else:
        import os

        replace = os.replace

        def fail_save(source, destination):
            if Path(destination).name == "src.md":
                raise OSError("device unavailable")
            return replace(source, destination)

        monkeypatch.setattr(os, "replace", fail_save)

    with pytest.raises(
        asyncio.CancelledError if failure == "cancel" else (ValueError, RuntimeError, OSError)
    ):
        await refresh_pipeline(root)
    candidate = _candidate(root)
    status = json.loads((candidate / "status.json").read_text(encoding="utf-8"))
    journal = json.loads((candidate / "execution.json").read_text(encoding="utf-8"))
    (group_id,) = status["affected_groups"]
    assert journal["group_states"][group_id]["state"] == "failed"
    assert status["overall_status"] == status["groups"][group_id] == "failed"
    assert status["stages"]["module_docs"] == "failed"
    assert status["failures"] and marker not in json.dumps([status, journal])
    assert read_current_pointer(root) == pointer
    assert (knowledge_root(root) / "agents/src.md").read_text(encoding="utf-8") == "# Price"

    if failure == "write":
        monkeypatch.setattr(os, "replace", replace)
    workspace.doc = "# Updated"
    workspace.calls.clear()
    retried = await refresh_pipeline(root)
    assert retried.resumed and retried.overall_status == "success" and not retried.failures
    assert len(workspace.calls) == 1 and workspace.calls[0].startswith("RefreshModule_")
    assert read_current_pointer(root) != pointer
    assert (knowledge_root(root) / "agents/src.md").read_text(encoding="utf-8") == "# Updated"


@pytest.mark.asyncio
async def test_incremental_usage_includes_planner_and_verifier(workspace):
    await _change(workspace)
    result = await refresh_pipeline(workspace.root)
    assert result.mode == "incremental"
    assert result.token_usage.total_tokens == 30
    assert len(workspace.calls) == result.token_usage.attempts == 3
    assert result.stage_token_usage["impact_plan"].total_tokens == 20


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["RB_API_CONCURRENCY", "RB_REFRESH_CONCURRENCY"])
async def test_invalid_concurrency_rejected_before_model_work(workspace, monkeypatch, name):
    monkeypatch.setenv(name, "0")
    with pytest.raises(ValueError, match=name):
        await refresh_pipeline(workspace.root)
    assert not workspace.calls
    assert read_current_pointer(workspace.root) is None


@pytest.mark.asyncio
async def test_interrupted_recovery_keeps_other_successful_groups(workspace, monkeypatch):
    from repobrain_engine.hub import scanner

    root = workspace.root
    workspace.conventions = None
    assert (await refresh_pipeline(root)).overall_status == "failed"
    candidate = _candidate(root)
    assert (candidate / "agents/src.md").is_file()
    (candidate / "scan_report.json").unlink()

    def interrupted(*args):
        raise asyncio.CancelledError()

    workspace.calls.clear()
    with monkeypatch.context() as recovery:
        recovery.setattr(scanner, "full_scan", interrupted)
        with pytest.raises(asyncio.CancelledError):
            await refresh_pipeline(root)
    workspace.conventions = "# Conventions"
    assert (await refresh_pipeline(root)).resumed
    assert not any(name.startswith("RefreshModule_") for name in workspace.calls)


@pytest.mark.asyncio
async def test_changed_group_invalidates_old_incremental_routing_map(workspace, monkeypatch):
    from repobrain_engine.hub import incremental

    root = workspace.root
    pointer = await _change(workspace)
    render = incremental.update_related_artifacts

    def interrupt_after_render(*args):
        render(*args)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as first_try:
        first_try.setattr(incremental, "update_related_artifacts", interrupt_after_render)
        with pytest.raises(RuntimeError, match="interrupted"):
            await refresh_pipeline(root)
    assert read_current_pointer(root) == pointer
    candidate = _candidate(root)
    (candidate / "agents/src.md").unlink()
    workspace.doc = "# Updated price"
    result = await refresh_pipeline(root)
    assert result.resumed and result.overall_status == "success"
    assert "Updated price" in (knowledge_root(root) / "map.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_sensitive_snippets_are_redacted_before_scan_storage_and_prompt(workspace):
    root = workspace.root
    marker = "synthetic-for-reproduction"
    atomic_write_text(root / "README.md", "Authorization: Bearer " + marker)
    run_git(["add", "README.md"], cwd=root).check_returncode()
    run_git(["commit", "-qm", "example"], cwd=root).check_returncode()
    assert (await refresh_pipeline(root)).overall_status == "success"
    assert marker not in (knowledge_root(root) / "scan_report.json").read_text(encoding="utf-8")
    assert all(marker not in prompt for prompt in workspace.prompts)


@pytest.mark.asyncio
async def test_incremental_preflight_rejects_ambiguous_artifact_owners(workspace):
    root = workspace.root
    assert (await refresh_pipeline(root)).overall_status == "success"
    pointer = read_current_pointer(root)
    workspace.calls.clear()
    for module in ("用户", "订单"):
        atomic_write_text(root / module / "service.py", "def service(): return 1\n")
        run_git(["add", module], cwd=root).check_returncode()
    run_git(["commit", "-qm", "conflicting module paths"], cwd=root).check_returncode()
    with pytest.raises((RuntimeError, ValueError), match="collision"):
        await refresh_pipeline(root)
    assert not workspace.calls
    assert read_current_pointer(root) == pointer


def _fact(line):
    return json.dumps(
        {
            "claims": [
                {
                    "file": "src/service.py",
                    "start_line": line,
                    "end_line": line,
                    "symbol": "price",
                    "kind": "rule",
                    "quote": "def price(): return 1",
                    "statement": "price always returns the value 1.",
                    "terms": ["价格", "price"],
                }
            ]
        }
    )


@pytest.mark.asyncio
async def test_changed_line_numbers_force_reanalysis_of_semantic_noop(workspace, monkeypatch):
    root = workspace.root
    monkeypatch.setenv("RB_CONTEXT_FACTS", "1")
    reset_settings()
    workspace.doc = _fact(1)
    assert (await refresh_pipeline(root)).stages["facts"] == "success"
    previous = knowledge_root(root)
    atomic_write_text(root / "src/service.py", "# docs\ndef price(): return 1\n")
    run_git(["commit", "-am", "comment only"], cwd=root).check_returncode()
    workspace.changed = False
    workspace.doc = _fact(2)
    workspace.calls.clear()
    status = await refresh_pipeline(root)
    assert status.overall_status == "success" and status.mode == "incremental"
    assert len(status.affected_groups) == 1
    assert sum(name.startswith("RefreshModule_") for name in workspace.calls) == 1
    current = knowledge_root(root)
    assert current != previous
    assert "service.py:1-1" in (previous / "agents/src.md").read_text(encoding="utf-8")
    assert "service.py:2-2" in (current / "agents/src.md").read_text(encoding="utf-8")
    (current / "facts.json").unlink()
    with pytest.raises(RuntimeError, match="facts index"):
        await refresh_pipeline(root)
    assert knowledge_root(root) == current


@pytest.mark.asyncio
async def test_failed_facts_validation_never_moves_pointer(workspace, monkeypatch):
    root = workspace.root
    assert (await refresh_pipeline(root)).overall_status == "success"
    pointer = read_current_pointer(root)
    monkeypatch.setenv("RB_CONTEXT_FACTS", "1")
    reset_settings()
    workspace.doc = _fact(3)
    status = await refresh_pipeline(root, full=True)
    assert status.overall_status == "failed" and status.stages["module_docs"] == "failed"
    assert read_current_pointer(root) == pointer
    workspace.doc = _fact(1)
    recovered = await refresh_pipeline(root)
    assert recovered.resumed and recovered.overall_status == "success"
    assert (knowledge_root(root) / "facts.json").is_file()
    assert read_current_pointer(root) != pointer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "review",
    [
        {"supported": [], "rejected": [0]},
        {"supported": [], "rejected": []},
        {"supported": [0], "rejected": [0]},
        {"supported": [1], "rejected": []},
    ],
)
async def test_rule_with_matching_location_but_failed_review_is_not_published(
    workspace, monkeypatch, review
):
    root = workspace.root
    monkeypatch.setenv("RB_CONTEXT_FACTS", "1")
    reset_settings()
    workspace.doc = _fact(1).replace("always returns the value 1", "always returns the value 9")
    workspace.review = review
    status = await refresh_pipeline(root)
    assert status.overall_status == "failed" and read_current_pointer(root) is None
    assert workspace.calls.count("ClaimReviewer") == 1
    assert status.stage_token_usage["fact_review"].attempts == 1
    assert not list((root / ".repobrain/generations").glob("*/agents/**/*.md"))


@pytest.mark.asyncio
async def test_incremental_rebuilds_a_missing_checkpoint_even_if_source_unchanged(
    workspace, monkeypatch
):
    root = workspace.root
    monkeypatch.setenv("RB_CONTEXT_FACTS", "1")
    reset_settings()
    workspace.doc = _fact(1)
    assert (await refresh_pipeline(root)).overall_status == "success"
    first = knowledge_root(root)
    (first / "agents/src.facts.json").unlink()
    atomic_write_text(root / "README.md", "Changed docs")
    run_git(["add", "README.md"], cwd=root).check_returncode()
    run_git(["commit", "-qm", "docs only"], cwd=root).check_returncode()
    workspace.changed = False
    workspace.calls.clear()
    status = await refresh_pipeline(root)
    assert status.mode == "incremental" and status.overall_status == "success"
    assert (knowledge_root(root) / "agents/src.facts.json").is_file()
    assert not (first / "agents/src.facts.json").exists()


@pytest.mark.asyncio
async def test_untracked_ignored_files_never_become_model_inputs(workspace, monkeypatch):
    """A clean Git status can hide ordinary local files, including a local entry point."""
    from agents import Runner

    root = workspace.root
    atomic_write_text(root / ".gitignore", "local.py\nnotes/\nREADME.md\n")
    atomic_write_text(root / "package.json", '{"main":"local.py"}')
    run_git(["add", ".gitignore", "package.json"], cwd=root).check_returncode()
    run_git(["commit", "-qm", "Add local files policy"], cwd=root).check_returncode()
    marker = "private-local-only-text"
    for file in ("src/local.py", "notes/app.py", "README.md", "local.py"):
        atomic_write_text(root / file, f"# {marker}\n")
    worker = Runner.run
    sent = []

    async def record(agent, prompt, **kwargs):
        sent.append(prompt + agent.instructions)
        return await worker(agent, prompt, **kwargs)

    monkeypatch.setattr(Runner, "run", record)
    monkeypatch.setenv("RB_CONTEXT_FACTS", "1")
    reset_settings()
    workspace.doc = _fact(1)
    status = await refresh_pipeline(root)
    assert sent and all(marker not in message for message in sent)
    assert status.overall_status == "success"
    assert set(status.modules) == {"src"}
    scan = (knowledge_root(root) / "scan_report.json").read_text(encoding="utf-8")
    assert marker not in scan and "src/local.py" not in scan
