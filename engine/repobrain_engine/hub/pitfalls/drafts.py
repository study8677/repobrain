"""Deduplicate and store unreviewed test, review and Git observations separately from confirmed advice."""

from __future__ import annotations

import json
from collections.abc import Iterable
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from .._utils import redact_secrets
from ..storage import atomic_write_text
from .files import (
    _check_cancellation,
    _checked_content,
    _control_text,
    _record_operation,
    _safe_control_path,
)
from .models import LivingKnowledgeError, _redact_output, _validate_text_encoding

DRAFTS_FILENAME = "pitfall_drafts.jsonl"
Row = dict[str, Any]


def _digest(*fields: object) -> str:
    return sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _path(name: str) -> str:
    if not isinstance(name, str):
        raise TypeError("Expected a file path.")
    return PurePosixPath(redact_secrets(name).replace("\\", "/")).as_posix() if name else ""


def incident_fingerprint(source_kind: str, scope: Iterable[str] | str, target: str, source_id: str) -> str:
    paths = [scope] if isinstance(scope, str) else scope
    return _digest(
        source_kind.strip().lower(),
        sorted({_path(path) for path in paths}),
        " ".join(target.split()),
        source_id.strip(),
    )


def candidate_draft(source_kind: str, source_id: str, target: str, **fields: Any) -> Row:
    fingerprint = incident_fingerprint(source_kind, fields["scope"], target, source_id)
    return {
        **fields,
        "source_kind": source_kind,
        "source_id": source_id,
        "id": f"incident-{fingerprint}",
        "incident_id": f"incident-{fingerprint}",
        "incident_fingerprint": fingerprint,
        "occurrence_count": 1,
        "status": "candidate_draft",
        "authority": "auto_captured",
        "enforcement": "advisory_only",
    }


class _Draft(BaseModel):
    id: str
    incident_id: str
    incident_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_id: str = Field(min_length=1)
    source_kind: str
    scope: list[str] = Field(min_length=1, max_length=1)
    occurrence_count: int = Field(ge=1)
    status: Literal["candidate_draft", "approved"]
    authority: Literal["auto_captured", "human_approved"]
    enforcement: Literal["advisory_only", "blocking"]


class _TestFailure(_Draft):
    runner: str
    test_id: str = Field(min_length=1)
    file: str
    line: int | None
    error_type: str
    failure_fingerprint: str
    # Older pytest records predate the FAILED/ERROR distinction.
    summary_status: Literal["FAILED", "ERROR"] | None = None


class _Review(_Draft):
    comment_id: str = Field(min_length=1)
    permalink: str
    file: str
    line: int | None
    guidance: str
    hunk_context: str
    commit_sha: str


class _Correction(_Draft):
    commit: str | None
    bad_blob: str
    good_blob: str
    bad_span: list[int] = Field(min_length=2, max_length=2)
    title: str
    prevention_rule: str
    symptom: str
    anchors: list[dict[str, str]]
    changes: list[dict[str, str | int]]
    signals: list[str]
    specificity: int
    confidence: int
    kind: str
    related_incidents: list[str] = Field(default_factory=list)


def _validate_draft(row: Row) -> None:
    """Validate without rewriting legacy or additional fields on a duplicate."""
    kind = row.get("source_kind")
    if kind == "test_failure":
        schema = _TestFailure
    elif kind == "pr_review":
        schema = _Review
    elif kind in ("staged", "working", "commit"):
        schema = _Correction
    else:
        raise ValueError("Missing or invalid source_kind.")
    try:
        draft = schema.model_validate(row, strict=True)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        field = ".".join(map(str, error["loc"]))
        raise ValueError(f"Invalid draft {field}: {error['msg']}") from None
    if draft.id != draft.incident_id or draft.id != f"incident-{draft.incident_fingerprint}":
        raise ValueError("Inconsistent draft id.")
    # Old correction records can carry review metadata. It stays on disk only.
    if isinstance(draft, _Correction) and "candidate_matcher" in row:
        return
    if (draft.status, draft.authority, draft.enforcement) != ("candidate_draft", "auto_captured", "advisory_only"):
        raise ValueError("Invalid candidate authority or enforcement.")


def _read(root: Path) -> dict[str, Row]:
    rows = {}
    for number, line in enumerate(_control_text(root, DRAFTS_FILENAME).split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise TypeError("Expected a draft with a string id.")
            _validate_text_encoding(row, DRAFTS_FILENAME)
            _validate_draft(row)
            if row["id"] in rows:
                raise ValueError("Duplicate draft id.")
            rows[row["id"]] = row
        except (TypeError, ValueError) as exc:
            raise LivingKnowledgeError(f"{DRAFTS_FILENAME}:{number}: {exc}") from None
    return rows


def _write(root: Path, rows: dict[str, Row]) -> None:
    content = "".join(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n" for d in rows.values())
    content = _checked_content(content, DRAFTS_FILENAME)
    path = _safe_control_path(root, DRAFTS_FILENAME)
    _check_cancellation(committing=True)
    atomic_write_text(path, content, newline="")


def capture(
    root: Path, drafts: list[Row], dry_run: bool, legacy_ids: dict[str, str] | None = None
) -> tuple[list[Row], int]:
    """Compare and insert under the same OS lock. Never refresh a duplicate's baseline."""
    batch_ids = {draft["id"] for draft in drafts}
    legacy_ids = legacy_ids or {}

    def insert() -> tuple[list[Row], int]:
        rows = _read(root)
        size = len(rows)
        selected = {}
        links_changed = False
        for draft in drafts:
            key = draft["id"]
            # An untagged historical pytest record may be an ERROR or a FAILED.
            # Reuse it only if a FAILED entry in this batch hasn't claimed it.
            legacy_key = legacy_ids.get(key)
            legacy_row = rows.get(legacy_key) if legacy_key else None
            if (
                legacy_row is not None
                and "summary_status" not in legacy_row
                and key not in rows
                and legacy_key not in batch_ids
            ):
                selected[legacy_key] = legacy_row
                continue
            stored = rows.setdefault(key, draft)
            if draft.get("related_incidents"):
                previous = stored.get("related_incidents", [])
                merged = sorted(set(previous).union(draft["related_incidents"]))
                if merged != previous:
                    stored["related_incidents"] = merged
                    links_changed = True
            # Keep older review metadata on disk. Only return fields in today's
            # draft schema so previous executable rules cannot resurface in MCP.
            selected[key] = {
                field: value
                for field, value in stored.items()
                if field in draft or field == "related_incidents"
            }
            for field in ("status", "authority", "enforcement"):
                selected[key][field] = draft[field]
        if not dry_run and (len(rows) > size or links_changed):
            _write(root, rows)
        return _redact_output(list(selected.values())), 0 if dry_run else len(rows) - size

    return _record_operation(root, dry_run, insert) if drafts else ([], 0)
