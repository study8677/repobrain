"""Check scoped context queries and engine argument forwarding."""

import re
from pathlib import Path
from unittest.mock import patch

from rb_cli.cli import app
from typer.testing import CliRunner


def test_new_context_prompt_cursor_ask_scope_and_facts_are_explicit(tmp_path):
    runner = CliRunner()
    manifest = tmp_path / "shop.json"
    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = runner.invoke(
            app,
            ["context", "退款给谁？", "--project", str(manifest), "--cursor", "page"],
        )
        assert result.exit_code == 0, result.output
        args = run.call_args.args
        assert (
            "--task=退款给谁？" in args
            and "--cursor=page" in args
            and "context.v2" in args
        )
        assert runner.invoke(app, ["refresh", "--facts"]).exit_code == 0
        assert "--facts" in run.call_args.args
        assert (
            runner.invoke(
                app, ["ask", "业务问题", "--repo", "web", "--project", str(manifest)]
            ).exit_code
            == 0
        )
        assert run.call_args.args[1:] == (
            "ask",
            "业务问题",
            "--project",
            str(manifest),
            "--repo",
            "web",
        )


def test_context_wrapper_preserves_multiple_targets_and_exit_code(tmp_path):
    runner = CliRunner()
    with patch("rb_cli.commands.common.run_hub", return_value=3) as run:
        result = runner.invoke(
            app,
            [
                "context",
                "--project",
                "shop.json",
                "--workspace",
                str(tmp_path),
                "--anchor",
                "submitRefund",
                "--anchor",
                "payment",
                "--file",
                "api:a.py",
                "--impact",
                "--json",
                "--repo",
                "api",
                "--repo",
                "web",
            ],
        )
        assert result.exit_code == 3
        assert run.call_args.args == (
            tmp_path.resolve(),
            "context",
            "--project",
            str(Path("shop.json").resolve()),
            "--repo",
            "api",
            "--repo",
            "web",
            "--budget",
            "6000",
            "--anchor=submitRefund",
            "--anchor=payment",
            "--file=api:a.py",
            "--impact",
            "--json",
        )


def test_project_refresh_wrapper(tmp_path):
    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = CliRunner().invoke(
            app,
            [
                "refresh",
                "-w",
                str(tmp_path),
                "--scan-only",
                "--repo",
                "api",
                "--jobs",
                "2",
            ],
        )
        assert result.exit_code == 0
        assert run.call_args.args == (
            tmp_path.resolve(),
            "refresh",
            "--repo",
            "api",
            "--scan-only",
            "--jobs",
            "2",
        )


def test_refresh_help_explains_modes_default_jobs_and_conflicts():
    with patch("rb_cli.commands.common.run_hub") as run:
        result = CliRunner().invoke(app, ["refresh", "--help"])
    assert result.exit_code == 0
    run.assert_not_called()
    # Rich inserts ANSI styling into captured output under CI.
    clean_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    text = " ".join(clean_output.replace("│", " ").split())
    assert "--status" in text
    assert "without refreshing" in text
    assert "--scan-only" in text
    assert "without invoking a model" in text
    assert "--facts" in text
    assert "configured model" in text
    assert "--jobs" in text
    assert "default: 2" in text
    assert "cannot be combined with --full, --scan-only, --facts, or --jobs" in text


def test_repeat_workspaces_keep_all_selected_paths(tmp_path):
    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = CliRunner().invoke(
            app,
            [
                "context",
                "-w",
                str(tmp_path / "api"),
                "-w",
                str(tmp_path / "web"),
                "--anchor",
                "item",
            ],
        )
        assert result.exit_code == 0
        assert run.call_args.args[0] == tmp_path.resolve() / "web"
        assert run.call_args.args[-2:] == (
            "--workspace",
            str(tmp_path.resolve() / "api"),
        )


def test_context_wrapper_forwards_task_as_joined_option(tmp_path):
    runner = CliRunner()
    with patch("rb_cli.commands.common.run_hub", return_value=2) as run:
        result = runner.invoke(
            app,
            [
                "context",
                "--workspace",
                str(tmp_path),
                "--task=--enable-feature",
                "--impact",
            ],
        )
        assert result.exit_code == 2
        assert run.call_args.args == (
            tmp_path.resolve(),
            "context",
            "--budget",
            "6000",
            "--task=--enable-feature",
            "--impact",
        )

    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = runner.invoke(
            app,
            [
                "context",
                "--workspace",
                str(tmp_path),
                "--task",
                "trace refund flow",
                "--json",
            ],
        )
        assert result.exit_code == 0
        assert run.call_args.args == (
            tmp_path.resolve(),
            "context",
            "--budget",
            "6000",
            "--task=trace refund flow",
            "--json",
        )

    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = runner.invoke(
            app,
            [
                "context",
                "--workspace",
                str(tmp_path),
                "--task",
                "",
            ],
        )
        assert result.exit_code == 0
        assert run.call_args.args == (
            tmp_path.resolve(),
            "context",
            "--budget",
            "6000",
        )


def test_context_wrapper_rejects_question_and_task_together(tmp_path):
    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = CliRunner().invoke(
            app,
            ["context", "positional question", "--task", "task question"],
        )
        assert result.exit_code == 2
        # Rich inserts ANSI styling into captured output under CI.
        assert "Use either a question or --task." in re.sub(
            r"\x1b\[[0-9;]*m", "", result.output
        )
        run.assert_not_called()


def test_context_help_explains_default_schemas_and_override():
    with patch("rb_cli.commands.common.run_hub") as run:
        result = CliRunner().invoke(app, ["context", "--help"])
    assert result.exit_code == 0
    run.assert_not_called()
    clean_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    text = " ".join(clean_output.replace("│", " ").split())
    assert "Positional questions default to context.v2" in text
    assert "--task defaults to context.v1" in text
    assert "--schema overrides either" in text
    assert "--task" in text and "--schema" in text


def test_context_help_explains_evidence_selection_offline():
    with patch("rb_cli.commands.common.run_hub") as run:
        result = CliRunner().invoke(app, ["context", "--help"])
    assert result.exit_code == 0
    run.assert_not_called()
    clean = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    text = " ".join(clean.replace("│", " ").split())
    for flag, description in (
        ("--anchor", "Literal symbol, route, event or error (repeatable)"),
        ("--file", "Seed file, repo:path for a project (repeatable)"),
        ("--expand", "Expand a current evidence ref (repeatable)"),
        ("--impact", "Trace potential contract consumers"),
        ("--budget", "Total JSON character budget (512–100000)"),
    ):
        assert description in text.split(flag, 1)[1].split("--", 1)[0]


def test_context_wrapper_forwards_explicit_schema_overrides(tmp_path):
    runner = CliRunner()
    common = ["--workspace", str(tmp_path)]
    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = runner.invoke(
            app,
            ["context", "refund flow", *common, "--schema", "context.v1"],
        )
        assert result.exit_code == 0
        assert run.call_args.args == (
            tmp_path.resolve(),
            "context",
            "--budget",
            "6000",
            "--schema",
            "context.v1",
            "--task=refund flow",
        )

    with patch("rb_cli.commands.common.run_hub", return_value=0) as run:
        result = runner.invoke(
            app,
            ["context", "--task", "refund flow", *common, "--schema", "context.v2"],
        )
        assert result.exit_code == 0
        assert run.call_args.args == (
            tmp_path.resolve(),
            "context",
            "--budget",
            "6000",
            "--schema",
            "context.v2",
            "--task=refund flow",
        )
