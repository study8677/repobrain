"""Integration tests for rb report and rb log-decision commands."""
from pathlib import Path

from typer.testing import CliRunner

from rb_cli.cli import app

runner = CliRunner()


def test_report_creates_file(tmp_path: Path) -> None:
    """rb report writes a timestamped entry to reports.md."""
    result = runner.invoke(
        app, ["report", "Found a critical bug", "--workspace", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert "Logged report" in result.output

    reports = tmp_path / ".repobrain" / "memory" / "reports.md"
    assert reports.exists()
    content = reports.read_text(encoding="utf-8")
    assert "Found a critical bug" in content


def test_log_decision_creates_file(tmp_path: Path) -> None:
    """rb log-decision writes a decision with rationale."""
    result = runner.invoke(
        app,
        [
            "log-decision",
            "Use PostgreSQL",
            "Team has deep expertise",
            "--workspace",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0
    assert "Logged decision" in result.output

    log = tmp_path / ".repobrain" / "decisions" / "log.md"
    assert log.exists()
    content = log.read_text(encoding="utf-8")
    assert "Use PostgreSQL" in content
    assert "Team has deep expertise" in content


def test_log_decision_repeated_entries_across_workspaces(tmp_path: Path) -> None:
    """Repeated log-decision calls append in order and isolate workspaces."""
    ws_a = tmp_path / "workspace_a"
    ws_b = tmp_path / "workspace_b"
    ws_a.mkdir()
    ws_b.mkdir()

    a_first = ("Use SQLite WAL", "Low overhead — preserves UTF-8 café & naïve entries ✓")
    a_second = ("Pin lockfile hashes", "Deterministic CI builds across hosts")
    b_only = ("Adopt Redis queue", "Decouple background workers in workspace B")

    for decision, rationale, ws in [
        (*a_first, ws_a),
        (*a_second, ws_a),
        (*b_only, ws_b),
    ]:
        res = runner.invoke(
            app,
            ["log-decision", decision, rationale, "--workspace", str(ws)],
        )
        assert res.exit_code == 0
        assert "Logged decision" in res.output

    log_a = ws_a / ".repobrain" / "decisions" / "log.md"
    log_b = ws_b / ".repobrain" / "decisions" / "log.md"
    assert log_a.exists()
    assert log_b.exists()

    content_a = log_a.read_text(encoding="utf-8")
    content_b = log_b.read_text(encoding="utf-8")

    for text in (*a_first, *a_second):
        assert content_a.count(text) == 1
        assert text not in content_b

    assert content_a.index(a_first[0]) < content_a.index(a_second[0])
    assert content_a.index(a_first[1]) < content_a.index(a_second[1])

    for text in b_only:
        assert content_b.count(text) == 1
        assert text not in content_a


def test_blank_report_is_rejected_without_creating_directories(tmp_path: Path) -> None:
    """Empty and whitespace-only reports fail without creating .repobrain/."""
    for blank in ("", "   ", "\n\t  "):
        result = runner.invoke(app, ["report", blank, "--workspace", str(tmp_path)])
        assert result.exit_code == 2
        assert "empty or whitespace-only" in result.output.lower()
    assert not (tmp_path / ".repobrain").exists()


def test_blank_decision_or_rationale_is_rejected_without_modifying_files(
    tmp_path: Path,
) -> None:
    """Blank decision text or rationale fails and leaves existing entries intact."""
    for decision, rationale in [
        ("", "Valid rationale"),
        ("   \n\t", "Valid rationale"),
        ("Valid decision", ""),
        ("Valid decision", "   \n "),
    ]:
        result = runner.invoke(
            app, ["log-decision", decision, rationale, "--workspace", str(tmp_path)]
        )
        assert result.exit_code == 2
        assert "empty or whitespace-only" in result.output.lower()
    assert not (tmp_path / ".repobrain").exists()

    first = runner.invoke(
        app,
        ["log-decision", "Line 1\nLine 2", "Because A\nAnd B", "--workspace", str(tmp_path)],
    )
    assert first.exit_code == 0
    log = tmp_path / ".repobrain" / "decisions" / "log.md"
    before = log.read_text(encoding="utf-8")
    assert "Line 1\nLine 2" in before
    assert "Because A\nAnd B" in before

    bad = runner.invoke(app, ["log-decision", "  ", "Nope", "--workspace", str(tmp_path)])
    assert bad.exit_code == 2
    assert log.read_text(encoding="utf-8") == before


def test_multiline_report_is_preserved(tmp_path: Path) -> None:
    """Meaningful multiline report messages are kept verbatim."""
    msg = "First line\n  indented second line"
    result = runner.invoke(app, ["report", msg, "--workspace", str(tmp_path)])
    assert result.exit_code == 0
    content = (tmp_path / ".repobrain" / "memory" / "reports.md").read_text(encoding="utf-8")
    assert msg in content
