#!/usr/bin/env python3
"""Render an offline Markdown PR review impact summary from context.v1 JSON."""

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


def _non_negative_int(doc: dict[str, Any], key: str) -> int:
    value = doc.get(key, 0)
    if not _is_int(value) or value < 0:
        raise ValueError(f"Field {key!r} must be a non-negative integer.")
    return value


def render_impact_summary(doc: dict[str, Any]) -> str:
    """Validate a context.v1 document and render a Markdown PR review summary."""
    if not isinstance(doc, dict) or doc.get("schema") != "context.v1":
        raise ValueError("Input must be a context.v1 JSON object.")

    evidence = doc.get("evidence")
    impact = doc.get("impact")
    if not isinstance(evidence, list) or not isinstance(impact, list):
        raise ValueError("context.v1 document must contain 'evidence' and 'impact' lists.")

    partial = bool(doc.get("partial", False))
    omitted = _non_negative_int(doc, "omitted")
    omitted_impact = _non_negative_int(doc, "omitted_impact")
    link_limit_reached = bool(doc.get("link_limit_reached", False))

    repos = doc.get("repos", [])
    if not isinstance(repos, list):
        raise ValueError("Field 'repos' must be a list.")
    unavailable_repos: list[str] = []
    for entry in repos:
        if not isinstance(entry, dict):
            raise ValueError("Each 'repos' entry must be an object.")
        state = entry.get("state")
        if state in {"unavailable", "missing", "error"} or "error" in entry:
            repo_id = entry.get("id")
            unavailable_repos.append(
                _escape_cell(repo_id) if isinstance(repo_id, str) and repo_id else "unknown"
            )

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

    limitations: list[str] = []
    if partial:
        limitations.append("Partial workspace coverage (`partial=true`).")
    if unavailable_repos:
        limitations.append(
            f"Unavailable repositories: {', '.join(unavailable_repos)}."
        )
    if omitted_impact > 0:
        limitations.append(
            f"{omitted_impact} impact row(s) omitted due to budget (`omitted_impact={omitted_impact}`)."
        )
    if omitted > 0:
        limitations.append(
            f"{omitted} evidence item(s) omitted due to budget (`omitted={omitted}`)."
        )
    if link_limit_reached:
        limitations.append("Graph traversal stopped early (`link_limit_reached=true`).")

    out: list[str] = ["## PR Review Impact Summary", ""]
    if limitations:
        out.append("**Coverage: Limited**")
        for note in limitations:
            out.append(f"- {note}")
    else:
        out.append("**Coverage: Complete** (all scoped repositories verified; 0 omitted impact rows)")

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
