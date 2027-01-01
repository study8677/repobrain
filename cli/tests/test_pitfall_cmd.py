"""Verify advisory pitfall recording, retrieval and integration with engine prompts."""

import json
from pathlib import Path

import pytest
from rb_cli.cli import app
from rb_cli.commands import common
from repobrain_engine import _cli_entry
from repobrain_engine.hub import host_runner
from repobrain_engine.hub._utils import run_git
from repobrain_engine.hub.storage import atomic_write_text
from typer.testing import CliRunner

runner = CliRunner()


def pitfall(root: Path, command: str, *args: str, code: int = 0) -> dict:
    result = runner.invoke(app, ["pitfall", command, *args, "-w", str(root), "--json"])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.output)


def test_preview_record_and_list_in_home_workspace(tmp_path, monkeypatch):
    root = Path.home() / "project"
    atomic_write_text(root / "refund.py", "process_refund()\n")
    atomic_write_text(root / "test_refund.py", "test_refund()\n")
    monkeypatch.chdir(tmp_path)
    args = (
        "--title",
        "重复退款",
        "--symptom",
        "Retries pay twice",
        "--rule",
        "Reuse the request key",
        "--root-cause",
        "Missing key",
        "--anchor",
        "refund.py:1",
        "--anchor",
        "test_refund.py",
    )
    assert pitfall(root, "list") == {"pitfalls": []}
    preview = pitfall(root, "add", *args, "--dry-run")
    assert preview["dry_run"] and not (root / ".repobrain").exists()
    actual = pitfall(Path("~/project"), "add", *args)
    assert actual == {**preview, "dry_run": False}
    assert [a["file"] for a in actual["anchors"]] == ["refund.py"]
    assert actual["action"] == "created"
    (saved,) = pitfall(root, "list")["pitfalls"]
    assert saved["title"] == "重复退款" and saved["id"] == actual["id"]
    assert saved["recurrence_count"] == 1
    result = runner.invoke(app, ["pitfall", "list", "-w", str(root)])
    assert "重复退款" in result.output and "Reuse the request key" in result.output
    assert not (tmp_path / "~").exists()


@pytest.mark.parametrize(
    "options",
    [
        ["", "-r", "Check keys"],
        ["Bad key", "-r", " "],
        ["Bad key", "--symptom", "other", "-r", "Check keys"],
        ["Bad key", "-r", "Check keys", "--anchor", "missing.py"],
        ["Bad key", "-r", "Check keys", "--anchor", "../outside.py"],
        ["Bad key", "-r", "Check keys", "--anchor", "test_keys.py"],
    ],
)
def test_invalid_add_is_reported_without_writes(tmp_path, options):
    atomic_write_text(tmp_path / "test_keys.py", "assert True\n")
    assert pitfall(tmp_path, "add", *options, code=2)["error"]
    assert not (tmp_path / ".repobrain").exists()


def test_corrupt_store_is_reported_and_preserved(tmp_path):
    store = tmp_path / ".repobrain/pitfalls.jsonl"
    atomic_write_text(store, "{")
    for command in (["list"], ["add", "Bad key", "-r", "Check keys"]):
        assert "malformed JSON" in pitfall(tmp_path, *command, code=1)["error"]
    assert store.read_bytes() == b"{"


def test_redacts_secrets_before_saving_and_reading(tmp_path, monkeypatch):
    secret = "sk-live1234567890"
    record = pitfall(tmp_path, "add", f"Leaked {secret}", "-r", "Use protected storage")
    assert secret not in json.dumps(record)
    assert secret not in (tmp_path / ".repobrain/pitfalls.jsonl").read_text(
        encoding="utf-8"
    )
    monkeypatch.setenv("SERVICE_API_KEY", "protected")
    assert "protected" not in json.dumps(pitfall(tmp_path, "list"))


def test_recurring_code_examples_stay_advisory_in_context(tmp_path, monkeypatch):
    atomic_write_text(tmp_path / "refund.py", "def refund(): return True\n")
    for args in (
        ["init", "-q", "--template="],
        ["add", "refund.py"],
        [
            "-c",
            "user.email=test@example.org",
            "-c",
            "user.name=Test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "seed",
        ],
    ):
        run_git(args, cwd=tmp_path).check_returncode()

    for count in (1, 2):
        saved = pitfall(
            tmp_path,
            "add",
            "Duplicate refund from `pay()`",
            "--id",
            "duplicate",
            "--rule",
            "Avoid `pay()` on retry",
            "--anchor",
            "refund.py",
        )
        assert saved["recurrence_count"] == count
        assert saved["status"] == "advisory"
    assert len(pitfall(tmp_path, "list")["pitfalls"]) == 1

    def context(workspace, command, *args):
        assert command == "context"
        _cli_entry.context_main([*args, "--workspace", str(workspace)])
        return 0

    monkeypatch.setattr(common, "run_hub", context)
    result = runner.invoke(app, ["context", "refund", "-w", str(tmp_path)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["schema"] == "context.v2" and len(result.stdout.strip()) <= 6000
    (lesson,) = payload["living_knowledge"]["pitfalls"]
    assert lesson["id"] == "duplicate" and not lesson.get("guardrail")
    assert lesson["prevention_rule"] == "Avoid `pay()` on retry"
    assert not (tmp_path / ".repobrain/guardrails.json").exists()


def test_ask_receives_relevant_advice_without_changing_question(tmp_path, monkeypatch):
    pitfall(
        tmp_path, "add", "Refund retries pay twice", "--rule", "Reuse the request key"
    )
    pitfall(tmp_path, "add", "Cache eviction", "--rule", "Bound memory")
    monkeypatch.setenv("RB_HOST_RUNNER", "generic")
    monkeypatch.setenv("RB_HOST_COMMAND", "offline-test")
    monkeypatch.setenv("RB_ASK_RETRIEVAL_FIRST", "0")
    prompts = []

    async def capture(**kwargs):
        prompts.append(kwargs)
        return host_runner.HostRunnerAnswer("Reviewed", [], [])

    def ask(workspace, command, *args):
        assert command == "ask"
        _cli_entry.ask_main([*args, "--workspace", str(workspace)])
        return 0

    monkeypatch.setattr(host_runner, "run_host_runner", capture)
    monkeypatch.setattr(common, "run_hub", ask)
    question = "How do refund retries work?"
    result = runner.invoke(app, ["ask", question, "-w", str(tmp_path), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["question"] == question
    (prompt,) = prompts
    assert prompt["question"] == question
    assert "Reuse the request key" in prompt["context"]
    assert "Bound memory" not in prompt["context"]
