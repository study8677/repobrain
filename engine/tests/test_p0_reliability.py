"""Regression tests for P0 reliability fixes (locking, map concurrency, redaction, provider isolation, UTF-8 git)."""
from __future__ import annotations

import asyncio
import os
import pathlib
import re
from types import SimpleNamespace

import pytest
from repobrain_engine.hub import _providers, refresh_pipeline
from repobrain_engine.hub._utils import redact_secrets, run_git
from repobrain_engine.hub.storage import refresh_lock


def test_no_text_subprocess_run_missing_utf8_encoding() -> None:
    """Every subprocess.run(..., text=True) in engine must specify encoding= for Windows safety."""
    root = pathlib.Path(__file__).resolve().parents[1] / "repobrain_engine"
    missing: list[str] = []
    for path in sorted(root.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        for match in re.finditer(r"subprocess\.run\([^)]{0,450}\)", source, re.DOTALL):
            block = match.group(0)
            if "text=True" in block and "encoding=" not in block:
                line = source[: match.start()].count("\n") + 1
                missing.append(f"{path.relative_to(root)}:{line}")
    assert missing == []


def test_run_git_handles_utf8_commit_messages(tmp_path) -> None:
    assert run_git(["init"], cwd=tmp_path).returncode == 0
    assert run_git(["config", "user.email", "test@example.com"], cwd=tmp_path).returncode == 0
    assert run_git(["config", "user.name", "测试用户"], cwd=tmp_path).returncode == 0
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    assert run_git(["add", "a.txt"], cwd=tmp_path).returncode == 0
    assert run_git(["commit", "-m", "支持中文提交信息"], cwd=tmp_path).returncode == 0
    log = run_git(["log", "-1", "--format=%s"], cwd=tmp_path)
    assert log.returncode == 0
    assert log.stdout.strip() == "支持中文提交信息"


def test_refresh_lock_blocks_concurrent_holder_and_releases(tmp_path) -> None:
    with (
        refresh_lock(tmp_path),
        pytest.raises(RuntimeError, match="Another RepoBrain refresh is active"),
        refresh_lock(tmp_path),
    ):
        pass
    # After exit, lock can be acquired again cleanly.
    with refresh_lock(tmp_path) as lock_path:
        assert lock_path.exists()
    # Read after releasing the lock because Windows msvcrt byte-range locks are mandatory.
    assert lock_path.read_text(encoding="utf-8").strip() == str(os.getpid())


def test_short_env_password_preserves_identifiers(monkeypatch) -> None:
    monkeypatch.setenv("PGPASSWORD", "root")
    monkeypatch.setenv("SERVICE_TOKEN", "demo12345678")
    raw = "pitfalls.jsonl:1.root_cause app_root (root) PGPASSWORD=root prefix_demo12345678"
    assert redact_secrets(raw) == (
        "pitfalls.jsonl:1.root_cause app_root (<redacted>) PGPASSWORD=<redacted> prefix_<redacted>"
    )


def test_redact_secrets_covers_patterns_and_env(monkeypatch) -> None:
    monkeypatch.setenv("CUSTOM_SERVICE_TOKEN", "tok-super-secret-value")
    raw = (
        "Authorization: Bearer abc.def.ghi "
        "OPENAI_API_KEY=plain123 sk-1234567890 AIzaSyTestKey123 "
        "leaked=tok-super-secret-value"
    )
    cleaned = redact_secrets(raw)
    assert "abc.def.ghi" not in cleaned
    assert "plain123" not in cleaned
    assert "1234567890" not in cleaned
    assert "AIzaSyTestKey123" not in cleaned
    assert "tok-super-secret-value" not in cleaned


@pytest.mark.asyncio
async def test_provider_failover_is_task_scoped_and_does_not_mutate_env(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://orig.example/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "orig-key")
    monkeypatch.setenv("OPENAI_MODEL", "orig-model")

    seen_models: list[str] = []
    providers = [
        _providers.ProviderConfig(model="m1", base_url="https://p1/v1", api_key="k1", label="p1"),
        _providers.ProviderConfig(model="m2", base_url="https://p2/v1", api_key="k2", label="p2"),
    ]

    async def op() -> str:
        override = _providers.current_provider_override()
        assert override is not None
        seen_models.append(override.model)
        if override.model == "m1":
            raise RuntimeError("503 Service Unavailable")
        return f"ok:{override.model}"

    result = await _providers.run_with_provider_failover(op, providers=providers, label="ask")
    assert result == "ok:m2"
    assert seen_models == ["m1", "m2"]
    assert _providers.current_provider_override() is None
    assert os.environ["OPENAI_BASE_URL"] == "https://orig.example/v1"
    assert os.environ["OPENAI_API_KEY"] == "orig-key"
    assert os.environ["OPENAI_MODEL"] == "orig-model"


@pytest.mark.asyncio
async def test_full_build_respects_api_concurrency_limit(tmp_path, monkeypatch, commit_workspace) -> None:
    from agents import Runner
    from repobrain_engine.config import use_workspace_settings
    from repobrain_engine.hub import agents
    from repobrain_engine.hub.storage import atomic_write_text, knowledge_root

    for i in range(6):
        atomic_write_text(tmp_path / f"mod{i}/entry.py", "value = 42\n")
    commit_workspace(tmp_path)
    monkeypatch.setattr(agents, "create_model", lambda _: "test-model")
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "0")
    monkeypatch.setenv("RB_API_CONCURRENCY", "2")
    monkeypatch.setenv("RB_REFRESH_RETRY_COUNT", "0")

    in_flight = 0
    max_in_flight = 0

    async def fake_run(agent, prompt, **kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.02)
        in_flight -= 1
        if agent.name == "RefreshGitAgent":
            atomic_write_text(knowledge_root(tmp_path) / "modules/_git_insights.md", "# Git")
        assert agent.name != "MapAgent"
        return SimpleNamespace(final_output="# Summary")

    monkeypatch.setattr(Runner, "run", fake_run)
    with use_workspace_settings(tmp_path):
        result = await refresh_pipeline.refresh_pipeline(tmp_path)
    assert result.overall_status == "success"
    assert (knowledge_root(tmp_path) / "map.md").read_text(encoding="utf-8").count("## mod") == 6
    assert max_in_flight == 2


def test_redact_secrets_handles_whitespace_env_secret(monkeypatch) -> None:
    monkeypatch.setenv("RB_DEMO_SECRET", "sample-left sample-right")
    redacted = redact_secrets("env RB_DEMO_SECRET=sample-left sample-right failed")
    assert "sample-left" not in redacted
    assert "sample-right" not in redacted
    assert "<redacted>" in redacted
