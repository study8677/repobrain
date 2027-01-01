"""Record, read and extract advisory lessons from production mistakes."""

from __future__ import annotations

import json
import re
from pathlib import Path

import typer

from rb_cli.commands.common import INSTALL_ENGINE_HINT, cli_error

app = typer.Typer(
    help="Add, list or extract advisory pitfalls. They never block edits or commits.",
    no_args_is_help=True,
)


def _workspace(path: str) -> Path:
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Workspace is not a directory: {root}")
    return root


def _plain_text(text: str) -> str:
    # The engine can infer executable matchers from repeated backtick-quoted
    # examples. Store these as prose so examples stay advisory on recurrence.
    return re.sub(r"`+([^`\n]+)`+", r"\1", text)


def _advice(record: dict) -> dict:
    """Expose only the lesson and its freshness, including for older records."""
    from repobrain_engine.hub._utils import redact_secrets

    return {
        **{
            key: redact_secrets(record[key])
            for key in (
                "id",
                "title",
                "symptom",
                "root_cause",
                "prevention_rule",
            )
        },
        "anchors": [
            {
                key: redact_secrets(value) if isinstance(value, str) else value
                for key, value in anchor.items()
            }
            for anchor in record["anchors"]
        ],
        "recurrence_count": record["recurrence_count"],
        "is_fresh": record["is_fresh"],
        "status": "advisory" if record["is_fresh"] else record["status"],
    }


@app.command("add")
def add(
    problem: str | None = typer.Argument(None, help="What went wrong."),
    rule: str = typer.Option(..., "--rule", "-r", help="How to prevent it next time."),
    title: str | None = typer.Option(
        None, "--title", "-t", help="Short label for the problem."
    ),
    symptom: str | None = typer.Option(
        None, "--symptom", "-s", help="Describe the problem by flag."
    ),
    root_cause: str = typer.Option("", "--root-cause", help="Why it happened."),
    anchor: list[str] | None = typer.Option(
        None,
        "--anchor",
        help="Production file or file:line (repeatable).",
    ),
    pitfall_id: str | None = typer.Option(
        None, "--id", help="Stable ID for repeat observations."
    ),
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without saving."),
    json_output: bool = typer.Option(False, "--json", help="Print the lesson as JSON."),
) -> None:
    """Save a problem and its prevention as advice for future tasks."""
    if problem is not None and symptom is not None:
        cli_error(
            "Use either PROBLEM or --symptom.", json_output=json_output, exit_code=2
        )
    problem = symptom if symptom is not None else problem
    if not problem or not problem.strip():
        cli_error(
            "Describe the problem to record.", json_output=json_output, exit_code=2
        )

    try:
        from repobrain_engine.hub import living_knowledge as knowledge
    except ImportError as exc:
        cli_error(f"{exc}. Install: {INSTALL_ENGINE_HINT}", json_output=json_output)
    try:
        record = knowledge.record_pitfall(
            _workspace(workspace),
            title=problem if title is None else title,
            symptom=_plain_text(problem),
            prevention_rule=_plain_text(rule),
            root_cause=root_cause,
            anchors=anchor,
            pitfall_id=pitfall_id,
            dry_run=dry_run,
        )
    except knowledge.LivingKnowledgeError as exc:
        cli_error(str(exc), json_output=json_output)
    except (ValueError, FileNotFoundError) as exc:
        cli_error(str(exc), json_output=json_output, exit_code=2)
    except (OSError, RuntimeError) as exc:
        cli_error(str(exc), json_output=json_output)

    lesson = _advice(record)
    action = record["recording"]["action"]
    if json_output:
        typer.echo(
            json.dumps(
                {**lesson, "action": action, "dry_run": dry_run}, ensure_ascii=False
            )
        )
        return
    label = "Preview" if dry_run else action.capitalize()
    typer.echo(
        f"{label} · {lesson['id']} · {lesson['title']} (seen {lesson['recurrence_count']}x)"
    )
    typer.echo(f"  {lesson['prevention_rule']}")


@app.command("list")
def list_pitfalls(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Project directory."),
    json_output: bool = typer.Option(
        False, "--json", help="Print the lessons as JSON."
    ),
) -> None:
    """Show saved pitfalls, including lessons seen only once."""
    try:
        from repobrain_engine.hub.living_knowledge import load_pitfalls

        lessons = [_advice(row) for row in load_pitfalls(_workspace(workspace))]
    except ImportError as exc:
        cli_error(f"{exc}. Install: {INSTALL_ENGINE_HINT}", json_output=json_output)
    except (RuntimeError, ValueError, OSError) as exc:
        cli_error(str(exc), json_output=json_output)

    if json_output:
        typer.echo(json.dumps({"pitfalls": lessons}, ensure_ascii=False))
        return
    if not lessons:
        typer.echo("No pitfalls recorded. Use rb pitfall add to save a lesson.")
    for lesson in lessons:
        typer.echo(
            f"{lesson['id']} · {lesson['title']} ({lesson['status']}, seen {lesson['recurrence_count']}x)"
        )
        typer.echo(f"  {lesson['prevention_rule']}")


@app.command("extract")
def extract(
    workspace: str = typer.Option(".", "--workspace", "-w", help="Git workspace root."),
    since: str | None = typer.Option(
        None, "--since", help="Git date, e.g. '2 weeks ago'."
    ),
    limit: int = typer.Option(
        50, "--limit", help="Recent non-merge commits to inspect (1–500)."
    ),
    write_drafts: bool = typer.Option(
        False, "--write-drafts", help="Save drafts for review."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview even with --write-drafts."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Print drafts and diff statistics as JSON."
    ),
) -> None:
    """Preview potential lessons from Git fixes and reverts."""
    try:
        from repobrain_engine.hub.pitfall_extraction import extract_pitfalls

        result = extract_pitfalls(
            _workspace(workspace),
            since=since,
            limit=limit,
            write_drafts=write_drafts,
            dry_run=dry_run,
        )
    except ImportError as exc:
        cli_error(f"{exc}. Install: {INSTALL_ENGINE_HINT}", json_output=json_output)
    except (RuntimeError, ValueError, OSError) as exc:
        cli_error(str(exc), json_output=json_output)
    if json_output:
        typer.echo(json.dumps(result, ensure_ascii=False))
        return
    typer.echo(
        f"Scanned {result['scanned']} commits, found {len(result['drafts'])} draft(s)"
    )
    for draft in result["drafts"]:
        typer.echo(f"  {draft['prevention_rule']}")
    if result["dry_run"]:
        typer.echo("Preview only. Use --write-drafts to save for review.")
    else:
        typer.echo(f"Saved {result['written']} new draft(s) to {result['draft_file']}")
