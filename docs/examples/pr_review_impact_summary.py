#!/usr/bin/env python3
"""Render an offline Markdown PR review impact summary from context.v1 JSON.

Usage:
    rb-context --anchor SYMBOL --impact | python docs/examples/pr_review_impact_summary.py

The coverage line only repeats what the input reports. Missing coverage fields are
shown as unknown, and empty impact results may mean --impact was not enabled.
"""

from __future__ import annotations

import json
import sys
from pathlib import PurePosixPath
from typing import Any


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _escape_cell(value: object) -> str:
    text = str(value).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("|", "\\|").strip()


def _validate_rel_path(path: Any) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Evidence path must be a non-empty relative path.")
    if path.startswith(("/", "\\")) or (len(path) >= 2 and path[1] == ":"):
        raise ValueError(f"Absolute evidence path is not allowed: {path!r}")
    if ".." in PurePosixPath(path.replace("\\", "/")).parts:
        raise ValueError(f"Parent traversal in evidence path is not allowed: {path!r}")
    return path


def _resolve_evidence(evidence: list[Any], idx: Any, field: str) -> dict[str, Any]:
    if not _is_int(idx) or not 0 <= idx < len(evidence):
        raise ValueError(f"Invalid {field} evidence reference: {idx!r}")
    item = evidence[idx]
    if not isinstance(item, dict):
        raise ValueError(f"Malformed evidence entry at index {idx}.")
    repo = item.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        raise ValueError(f"Evidence entry {idx} is missing a valid repository ID.")
    rel_path = _validate_rel_path(item.get("path"))
    lines = item.get("lines")
    if (
        not isinstance(lines, list)
        or len(lines) != 2
        or not _is_int(lines[0])
        or not _is_int(lines[1])
        or lines[0] < 1
        or lines[1] < lines[0]
    ):
        raise ValueError(f"Evidence entry {idx} has an invalid line range.")
    return {
        "repo": repo,
        "path": rel_path,
        "start": lines[0],
        "end": lines[1],
    }


def _format_location(loc: dict[str, Any]) -> str:
    return _escape_cell(f"{loc['repo']}:{loc['path']}:L{loc['start']}-L{loc['end']}")


def _optional_bool(doc: dict[str, Any], key: str) -> bool | None:
    """Return a coverage flag, or None when the input does not report it."""
    value = doc.get(key)
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"Field {key!r} must be true or false.")
    return value


def _optional_count(doc: dict[str, Any], key: str) -> int | None:
    """Return an omission count, or None when the input does not report it."""
    value = doc.get(key)
    if value is None:
        return None
    if not _is_int(value) or value < 0:
        raise ValueError(f"Field {key!r} must be a non-negative integer.")
    return value


_UNAVAILABLE_STATES = {"unavailable", "missing", "error"}
_CHECKED_STATES = {"indexed", "ancestor", "source_only"}
_COUNT_FIELDS = (
    ("omitted", "evidence item(s)"),
    ("omitted_links", "link(s)"),
    ("omitted_impact", "impact row(s)"),
)


def _coverage(doc: dict[str, Any], evidence: list[Any]) -> tuple[list[str], list[str], list[str]]:
    """Split the input's coverage metadata into limits, unknowns and checked repositories.

    Only what the document states is reported. A missing or null field is unknown,
    never assumed to be clean.
    """
    limits: list[str] = []
    unknown: list[str] = []

    partial = _optional_bool(doc, "partial")
    if partial is None:
        unknown.append("`partial` is not reported.")
    elif partial:
        limits.append("Partial workspace coverage (`partial=true`).")

    repos = doc.get("repos")
    checked: list[str] = []
    unavailable: list[str] = []
    unstated: list[str] = []
    if repos is None:
        unknown.append("Repository metadata (`repos`) is missing; checked repositories are unknown.")
    elif not isinstance(repos, list):
        raise ValueError("Field 'repos' must be a list.")
    elif not repos:
        unknown.append("`repos` lists no repositories; checked repositories are unknown.")
    for entry in repos or []:
        if not isinstance(entry, dict):
            raise ValueError("Each 'repos' entry must be an object.")
        repo_id = entry.get("id")
        has_valid_id = isinstance(repo_id, str) and bool(repo_id.strip())
        label = _escape_cell(repo_id) if has_valid_id else "unknown"
        state = entry.get("state")
        if state is not None and not isinstance(state, str):
            raise ValueError("Field 'state' in each 'repos' entry must be a string or null.")
        if state in _UNAVAILABLE_STATES or "error" in entry:
            unavailable.append(label)
        elif not has_valid_id or state not in _CHECKED_STATES:
            unstated.append(label)
        else:
            checked.append(label)
    if unavailable:
        limits.append(f"Unavailable repositories: {', '.join(unavailable)}.")
    if unstated:
        unknown.append(
            "Repositories without a recognised `id` and `state`: "
            f"{', '.join(unstated)}."
        )

    for key, noun in _COUNT_FIELDS:
        count = _optional_count(doc, key)
        if count is None:
            unknown.append(f"`{key}` is not reported.")
        elif count:
            limits.append(f"{count} {noun} omitted due to budget (`{key}={count}`).")

    link_limit = _optional_bool(doc, "link_limit_reached")
    if link_limit is None:
        unknown.append("`link_limit_reached` is not reported.")
    elif link_limit:
        limits.append("Graph traversal stopped early (`link_limit_reached=true`).")

    gaps = sum(1 for item in evidence if isinstance(item, dict) and item.get("gap"))
    if gaps:
        limits.append(
            f"{gaps} evidence item(s) report a `gap` (no counterpart verified in scope)."
        )
    return limits, unknown, checked


def render_impact_summary(doc: dict[str, Any]) -> str:
    """Validate a context.v1 document and render a Markdown PR review summary."""
    if not isinstance(doc, dict) or doc.get("schema") != "context.v1":
        raise ValueError("Input must be a context.v1 JSON object.")

    evidence = doc.get("evidence")
    impact = doc.get("impact")
    if not isinstance(evidence, list) or not isinstance(impact, list):
        raise ValueError("context.v1 document must contain 'evidence' and 'impact' lists.")

    limits, unknown, checked = _coverage(doc, evidence)

    resolved_rows: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
    for row in impact:
        if not isinstance(row, dict):
            raise ValueError("Each 'impact' entry must be an object.")
        target = _resolve_evidence(evidence, row.get("index"), "index")
        via = _resolve_evidence(evidence, row.get("via"), "via")
        confidence = row.get("confidence")
        reason = row.get("reason")
        if not isinstance(confidence, str) or not confidence.strip():
            raise ValueError("Impact row is missing a valid 'confidence'.")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Impact row is missing a valid 'reason'.")
        resolved_rows.append((target, via, confidence, reason))

    out: list[str] = ["## PR Review Impact Summary", ""]
    if limits:
        out.append("**Coverage: Limited**")
    elif unknown:
        out.append("**Coverage: Unknown** (the input does not report full coverage metadata)")
    else:
        out.append("**Coverage: No omissions reported**")
    for note in limits + unknown:
        out.append(f"- {note}")
    if checked:
        out.append(f"- Repositories reported as checked: {', '.join(checked)}.")
    if not limits and not unknown:
        out.append(
            "- Based only on this input's `partial`, `repos`, `omitted*` and "
            "`link_limit_reached` fields."
        )

    out.append("")
    if resolved_rows:
        out.append("| Target | Via | Confidence | Reason |")
        out.append("| --- | --- | --- | --- |")
        for target, via, confidence, reason in resolved_rows:
            out.append(
                f"| `{_format_location(target)}` | `{_format_location(via)}` "
                f"| {_escape_cell(confidence)} | {_escape_cell(reason)} |"
            )
    else:
        out.append(
            "No downstream impact candidates were reported. "
            "Impact rows are only produced when the context query enables impact "
            "tracing (`rb-context --impact`, or `impact: true` over MCP); check that "
            "it was enabled. "
            "This does not guarantee a safe merge; review callers and unindexed consumers manually."
        )
    return "\n".join(out) + "\n"


def main() -> int:
    raw = sys.stdin.read()
    try:
        doc = json.loads(raw)
        sys.stdout.write(render_impact_summary(doc))
    except (json.JSONDecodeError, ValueError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
