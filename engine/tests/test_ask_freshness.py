"""Tests for non-blocking ask freshness and health notices."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from repobrain_engine.hub.ask_pipeline import _build_workspace_health_notices


def _write_repobrain(tmp_path: Path, *, sha: str | None = "abc123") -> Path:
    rb_dir = tmp_path / ".repobrain"
    rb_dir.mkdir()
    if sha is not None:
        (rb_dir / ".last_refresh_sha").write_text(sha, encoding="utf-8")
    return rb_dir


def test_ask_fresh_workspace_has_no_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_repobrain(tmp_path)

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="0\n", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    assert _build_workspace_health_notices(tmp_path) == []


def test_ask_stale_workspace_reports_commit_lag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_repobrain(tmp_path)

    def _fake_run(*args, **kwargs):
        assert args[0] == ["git", "rev-list", "--count", "abc123..HEAD"]
        return subprocess.CompletedProcess(args[0], 0, stdout="3\n", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    notices = _build_workspace_health_notices(tmp_path)

    assert notices == [
        "⚠ Knowledge base is 3 commit(s) behind HEAD -- consider running rb-refresh."
    ]


def test_ask_missing_refresh_sha_silently_skips_freshness_check(
    tmp_path: Path,
) -> None:
    _write_repobrain(tmp_path, sha=None)

    assert _build_workspace_health_notices(tmp_path) == []


def test_ask_non_git_workspace_silently_skips_freshness_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_repobrain(tmp_path)

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 128, stdout="", stderr="fatal")

    monkeypatch.setattr("subprocess.run", _fake_run)

    assert _build_workspace_health_notices(tmp_path) == []


def test_ask_partial_status_reports_degraded_modules(tmp_path: Path) -> None:
    rb_dir = _write_repobrain(tmp_path, sha=None)
    (rb_dir / "status.json").write_text(
        json.dumps(
            {
                "refresh_run_id": "run",
                "overall_status": "partial",
                "modules": {
                    "api": "success",
                    "cli": "partial",
                    "worker": "failed",
                },
            }
        ),
        encoding="utf-8",
    )

    notices = _build_workspace_health_notices(tmp_path)

    assert notices == [
        "⚠ Knowledge base has partial/failed module knowledge for: cli, worker."
    ]


@pytest.mark.parametrize(
    "content",
    [
        b"{",
        b"\xff",
        b"null",
        b"[]",
        b'["partial"]',
        b'"partial"',
        b"3",
        b"{}",
        b'{"modules": null}',
        b'{"modules": ["cli"]}',
        b'{"modules": "partial"}',
    ],
)
def test_ask_unusable_status_metadata_has_no_notice(tmp_path: Path, content: bytes) -> None:
    rb_dir = _write_repobrain(tmp_path, sha=None)
    (rb_dir / "status.json").write_bytes(content)

    assert _build_workspace_health_notices(tmp_path) == []


_MIXED_MODULE_STATUSES = {
    "worker": "failed",
    "api": {},
    "docs": ["partial"],
    "jobs": None,
    "web": 1,
    "core": "success",
    "cli": "partial",
}


def test_ask_malformed_module_status_keeps_valid_degraded_modules(tmp_path: Path) -> None:
    rb_dir = _write_repobrain(tmp_path, sha=None)
    (rb_dir / "status.json").write_text(
        json.dumps({"modules": _MIXED_MODULE_STATUSES}),
        encoding="utf-8",
    )

    assert _build_workspace_health_notices(tmp_path) == [
        "⚠ Knowledge base has partial/failed module knowledge for: cli, worker."
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "notice"),
    [
        ([], ""),
        (None, ""),
        (
            {"modules": _MIXED_MODULE_STATUSES},
            "⚠ Knowledge base has partial/failed module knowledge for: cli, worker.\n",
        ),
    ],
)
async def test_ask_answer_survives_malformed_status_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: object,
    notice: str,
) -> None:
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import ask_pipeline as ask_mod

    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    reset_settings()
    rb_dir = _write_repobrain(tmp_path, sha=None)
    (rb_dir / "status.json").write_text(json.dumps(status), encoding="utf-8")

    async def _prepared_answer(*args, **kwargs):
        return "prepared answer"

    monkeypatch.setattr(ask_mod, "_ask_with_host_runner", _prepared_answer)

    assert await ask_mod.ask_pipeline(tmp_path, "What changed?") == f"{notice}prepared answer"


@pytest.mark.asyncio
async def test_ask_host_runner_prepends_workspace_health_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("RB_HOST_RUNNER", "codex")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    rb_dir = _write_repobrain(tmp_path)
    (rb_dir / "map.md").write_text("api: docs", encoding="utf-8")
    agents_dir = rb_dir / "agents"
    agents_dir.mkdir()
    (agents_dir / "api.md").write_text("agent docs", encoding="utf-8")

    from repobrain_engine.config import reset_settings

    reset_settings()

    async def _fake_host_runner(**kwargs):
        return "host answer"

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="1\n", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    from repobrain_engine.hub import ask_pipeline as ask_mod

    monkeypatch.setattr(ask_mod, "_ask_with_host_runner", lambda *args, **kwargs: _fake_host_runner())

    answer = await ask_mod.ask_pipeline(tmp_path, "What changed?")

    assert answer.startswith(
        "⚠ Knowledge base is 1 commit(s) behind HEAD -- consider running rb-refresh.\n"
    )
    assert answer.endswith("host answer")


# ---------------------------------------------------------------------------
# Manual-refresh reminder: rb-ask never mutates knowledge
# ---------------------------------------------------------------------------


class _AutoRefreshSettings:
    """Minimal settings stub exposing only the auto-refresh knobs."""

    def __init__(self, mode: str = "stale", lag: int = 20) -> None:
        self.RB_ASK_AUTO_REFRESH = mode
        self.RB_ASK_AUTO_REFRESH_LAG = lag


def _write_full_kb(tmp_path: Path, *, sha: str | None = "abc123") -> None:
    """Write artifacts that make _structured_artifacts_available() true."""
    rb_dir = _write_repobrain(tmp_path, sha=sha)
    (rb_dir / "map.md").write_text("api: docs", encoding="utf-8")
    agents_dir = rb_dir / "agents"
    agents_dir.mkdir()
    (agents_dir / "api.md").write_text("agent docs", encoding="utf-8")


def test_auto_refresh_off_never_triggers(tmp_path: Path) -> None:
    from repobrain_engine.hub.ask_pipeline import _should_auto_refresh

    # No KB at all, but mode is off → still no refresh.
    assert _should_auto_refresh(tmp_path, _AutoRefreshSettings(mode="off")) is None


def test_auto_refresh_first_run_triggers_when_kb_missing(tmp_path: Path) -> None:
    from repobrain_engine.hub.ask_pipeline import _should_auto_refresh

    reason = _should_auto_refresh(tmp_path, _AutoRefreshSettings(mode="first-only"))
    assert reason == "no knowledge base found"


def _write_map_and_documents(tmp_path: Path, entries: list[str]) -> Path:
    """Write map.md and the given agents/ entries; a trailing slash makes a directory."""
    rb_dir = _write_repobrain(tmp_path, sha=None)
    (rb_dir / "map.md").write_text("api: docs", encoding="utf-8")
    agents_dir = rb_dir / "agents"
    agents_dir.mkdir()
    for entry in entries:
        path = agents_dir / entry
        if entry.endswith("/"):
            path.mkdir()
        else:
            path.parent.mkdir(exist_ok=True)
            path.write_text("agent docs", encoding="utf-8")
    return agents_dir


_EMPTY_INVENTORIES = [
    pytest.param([], id="empty-agents"),
    pytest.param(["api/"], id="empty-group"),
    pytest.param([".draft.md"], id="hidden-document"),
    pytest.param(["api/.draft.md"], id="hidden-group-document"),
    pytest.param(["notes.txt", "api/notes.txt"], id="other-files"),
]


@pytest.mark.parametrize("entries", [["api.md"], ["api/group.md"], [".draft.md", "api/group.md"]])
def test_agent_documents_make_routing_available(tmp_path: Path, entries: list[str]) -> None:
    from repobrain_engine.hub.ask_pipeline import _structured_artifacts_available

    _write_map_and_documents(tmp_path, entries)

    assert _structured_artifacts_available(tmp_path)


@pytest.mark.parametrize("mode", ["stale", "off"])
@pytest.mark.parametrize("entries", _EMPTY_INVENTORIES)
@pytest.mark.asyncio
async def test_empty_inventory_is_reviewed_directly_with_reminder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entries: list[str],
    mode: str,
) -> None:
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import ask_pipeline as ask_mod

    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))
    monkeypatch.setenv("RB_ASK_AUTO_REFRESH", mode)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.delenv("RB_HOST_RUNNER", raising=False)
    reset_settings()
    _write_map_and_documents(tmp_path, entries)

    async def _direct_review(workspace: Path, question: str) -> str:
        return "direct review"

    monkeypatch.setattr(ask_mod, "answer_from_documents", lambda *args: pytest.fail("Nothing to route"))
    monkeypatch.setattr(ask_mod, "_ask_with_legacy_swarm", _direct_review)

    assert await ask_mod.ask_pipeline(tmp_path, "What changed?") == "direct review"
    reminder = "[refresh-needed] no knowledge base found"
    assert (reminder in capsys.readouterr().err) == (mode == "stale")


@pytest.mark.asyncio
async def test_linked_document_is_still_refused_by_the_inventory(tmp_path: Path) -> None:
    from repobrain_engine.hub import ask_pipeline as ask_mod
    from repobrain_engine.hub.ask_documents import DocumentInventory

    outside = tmp_path / "outside.md"
    outside.write_text("not part of the knowledge base", encoding="utf-8")
    agents_dir = _write_map_and_documents(tmp_path, [])
    try:
        (agents_dir / "api.md").symlink_to(outside)
    except OSError:
        pytest.skip("Symlinks are not available")

    # The availability check must neither raise nor hide the refusal behind a direct review.
    assert ask_mod._structured_artifacts_available(tmp_path)
    with pytest.raises(ValueError, match="Refusing linked knowledge document"):
        DocumentInventory.collect(tmp_path)


def test_legacy_first_only_now_warns_on_any_committed_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repobrain_engine.hub.ask_pipeline import _should_auto_refresh

    _write_full_kb(tmp_path)

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="999\n", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    assert _should_auto_refresh(tmp_path, _AutoRefreshSettings(mode="first-only")) == (
        "knowledge base is 999 commits behind HEAD"
    )


def test_auto_refresh_stale_triggers_past_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repobrain_engine.hub.ask_pipeline import _should_auto_refresh

    _write_full_kb(tmp_path)

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="25\n", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    reason = _should_auto_refresh(tmp_path, _AutoRefreshSettings(mode="stale", lag=20))
    assert reason == "knowledge base is 25 commits behind HEAD"


def test_manual_notice_ignores_legacy_lag_threshold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repobrain_engine.hub.ask_pipeline import _should_auto_refresh

    _write_full_kb(tmp_path)

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout="5\n", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    assert _should_auto_refresh(tmp_path, _AutoRefreshSettings(mode="stale", lag=20)) == (
        "knowledge base is 5 commits behind HEAD"
    )


@pytest.mark.asyncio
async def test_refresh_reminder_never_invokes_refresh_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ask emits a reminder but never executes refresh."""
    import repobrain_engine.hub.refresh_pipeline as refresh_mod
    from repobrain_engine.hub import ask_pipeline as ask_mod

    calls: list[tuple[Path, bool]] = []

    async def _fake_refresh(workspace, *, full: bool = False, **kwargs):
        calls.append((workspace, full))

    monkeypatch.setattr(refresh_mod, "refresh_pipeline", _fake_refresh)

    # No KB → first-run trigger regardless of mode.
    await ask_mod._maybe_auto_refresh(tmp_path, _AutoRefreshSettings(mode="stale"))

    assert calls == []


@pytest.mark.asyncio
async def test_refresh_reminder_does_not_touch_refresh_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old refresh function is unreachable from the reminder path."""
    import repobrain_engine.hub.refresh_pipeline as refresh_mod
    from repobrain_engine.hub import ask_pipeline as ask_mod

    async def _boom(workspace, *, full: bool = False, **kwargs):
        raise RuntimeError("refresh exploded")

    monkeypatch.setattr(refresh_mod, "refresh_pipeline", _boom)

    # Should return normally despite the refresh error.
    await ask_mod._maybe_auto_refresh(tmp_path, _AutoRefreshSettings(mode="first-only"))


@pytest.mark.asyncio
async def test_refresh_reminder_has_no_reentrancy_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reminder-only behavior has no mutable reentrancy guard."""
    import repobrain_engine.hub.refresh_pipeline as refresh_mod
    from repobrain_engine.hub import ask_pipeline as ask_mod

    called = False

    async def _fake_refresh(workspace, *, full: bool = False, **kwargs):
        nonlocal called
        called = True

    monkeypatch.setattr(refresh_mod, "refresh_pipeline", _fake_refresh)
    await ask_mod._maybe_auto_refresh(tmp_path, _AutoRefreshSettings(mode="first-only"))

    assert called is False
