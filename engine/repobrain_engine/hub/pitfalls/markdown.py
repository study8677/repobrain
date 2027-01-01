"""Load local Markdown rules and decision history and render advisory knowledge for Ask."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .._utils import redact_secrets
from .files import _control_text, _workspace_root
from .models import LEGACY_DECISIONS_RELPATH, RULES_FILENAME, _redact, _squash


def load_rules_md(workspace: Path | str) -> dict[str, str] | None:
    """Return ``{"path": ".repobrain/rules.md", "content": ...}`` or ``None`` if absent/empty."""
    content = _control_text(_workspace_root(workspace), RULES_FILENAME).strip()
    if not content:
        return None
    return {"path": f".repobrain/{RULES_FILENAME}", "content": redact_secrets(content)}


_LEGACY_FIELD_RE = re.compile(r"(?m)^\*\*(Decision|Rationale):\*\*[ \t]*")


def load_legacy_decisions_md(workspace: Path | str) -> list[dict[str, Any]]:
    """Parse the legacy ``rb log-decision`` log at ``.repobrain/decisions/log.md``.

    Each ``## <timestamp>`` block becomes a decision-shaped dict with
    ``legacy=True``, ``status="active"``, empty anchors and the heading as
    ``created_at``/``updated_at``.  Blocks without ``**Decision:**`` keep their
    whole body as ``decision`` so no content is dropped.
    """
    text = _control_text(_workspace_root(workspace), LEGACY_DECISIONS_RELPATH)
    blocks = re.split(r"(?m)^##[ \t]+", text)
    preamble = "\n".join(
        line for line in blocks[0].splitlines() if line.strip() and not line.lstrip().startswith("#")
    )
    raw_entries: list[tuple[str, str]] = [("preamble", preamble)] if preamble.strip() else []
    raw_entries.extend(
        (heading.strip(), body) for heading, _, body in (b.partition("\n") for b in blocks[1:])
    )
    entries: list[dict[str, Any]] = []
    for heading, body in raw_entries:
        marker = re.match(r"<!-- repobrain:decision:([A-Za-z0-9._-]{1,128}) -->\n", body)
        parts = _LEGACY_FIELD_RE.split(body)
        fields = {parts[i].casefold(): parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
        decision = fields.get("decision") or body.strip() or heading
        rationale = fields.get("rationale", "")
        digest = hashlib.sha256(f"{heading}\n{decision}\n{rationale}".encode()).hexdigest()[:10]
        first_line = decision.strip().splitlines()[0] if decision.strip() else heading
        entries.append(
            {
                "id": f"legacy-{digest}",
                "title": redact_secrets(first_line[:80]),
                "decision": redact_secrets(decision),
                "rationale": redact_secrets(rationale),
                "invariants": [],
                "scope": [],
                "anchors": [],
                "expires_at": None,
                "status": "active",
                "created_at": heading,
                "updated_at": heading,
                "legacy": True,
                **({"decision_id": marker[1]} if marker else {}),
            }
        )
    return entries


def _aligned_decisions(structured: list[dict], entries: list[dict]) -> tuple[set[str], list[dict]]:
    """Prefer stable mirror IDs. Older logs only identify decisions by their text."""
    ids = {d["id"] for d in structured}
    by_text = {_squash(_redact(d["decision"])): d["id"] for d in structured}
    matched, legacy_only = set(), []
    for entry in entries:
        key = entry.get("decision_id") or by_text.get(_squash(entry["decision"]))
        if key in ids:
            matched.add(key)
        else:
            legacy_only.append(entry)
    return matched, legacy_only


def _status_tag(record: Mapping[str, Any], default: str) -> str:
    if record["is_expired"]:
        return "[EXPIRED]"
    if record["is_drifted"]:
        return "[NEEDS_REVIEW - SOURCE DRIFTED]"
    return default


def render_living_knowledge_markdown(result: Mapping[str, Any]) -> str:
    """Render matched advice and decisions with explicit source drift and expiry warnings."""
    sections: list[str] = []
    rules = result.get("rules")
    if rules:
        suffix = "\n\n_(truncated)_" if rules.get("truncated") else ""
        sections.append(f"### Project Rules ({rules['path']})\n\n{rules['content']}{suffix}")

    pitfall_lines: list[str] = []
    for item in result.get("pitfalls") or []:
        tag = _status_tag(item, "[PITFALL]")
        scope = ", ".join(item.get("scope") or []) or "global"
        pitfall_lines.append(
            f"- {tag} **{item['title']}** (`{item['id']}`, seen {item['recurrence_count']}x, scope: {scope})"
        )
        pitfall_lines.append(f"  - Symptom: {item['symptom']}")
        if item.get("root_cause"):
            pitfall_lines.append(f"  - Root cause: {item['root_cause']}")
        pitfall_lines.append(f"  - Prevention: {item['prevention_rule']}")
        if item["is_expired"]:
            pitfall_lines.append(f"  - Expired at {item.get('expires_at')}: do not treat as current.")
        if item["is_drifted"]:
            pitfall_lines.append(f"  - Drift: {'; '.join(item['drift_reasons'])}")
    if pitfall_lines:
        sections.append("### Known Pitfalls\n\n" + "\n".join(pitfall_lines))

    decision_lines: list[str] = []
    for item in result.get("decisions") or []:
        tag = _status_tag(item, "[DECISION]")
        origin = " (legacy log)" if item.get("legacy") else ""
        decision_lines.append(f"- {tag} **{item['title']}** (`{item['id']}`){origin}")
        decision_lines.append(f"  - Decision: {item['decision']}")
        if item.get("rationale"):
            decision_lines.append(f"  - Rationale: {item['rationale']}")
        if item.get("invariants"):
            decision_lines.append(f"  - Invariants: {'; '.join(item['invariants'])}")
        if item["is_expired"]:
            decision_lines.append(f"  - Expired at {item.get('expires_at')}: do not treat as current.")
        if item["is_drifted"]:
            decision_lines.append(f"  - Drift: {'; '.join(item['drift_reasons'])}")
    if decision_lines:
        sections.append("### Architectural Decisions\n\n" + "\n".join(decision_lines))

    if result.get("warnings"):
        sections.append("### Freshness Warnings\n\n" + "\n".join(f"- {w}" for w in result["warnings"]))
    if not sections:
        return ""
    return "## RepoBrain Living Knowledge\n\n" + "\n\n".join(sections) + "\n"
