from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from rb_cli.cli import app


def test_context_wrapper_preserves_multiple_targets_and_exit_code(tmp_path):
    runner = CliRunner()
    with patch("rb_cli.cli._run_hub", return_value=3) as run:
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
    with patch("rb_cli.cli._run_hub", return_value=0) as run:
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


def test_repeat_workspaces_keep_all_selected_paths(tmp_path):
    with patch("rb_cli.cli._run_hub", return_value=0) as run:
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
    with patch("rb_cli.cli._run_hub", return_value=2) as run:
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

    with patch("rb_cli.cli._run_hub", return_value=0) as run:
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

    with patch("rb_cli.cli._run_hub", return_value=0) as run:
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
