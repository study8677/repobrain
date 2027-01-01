"""Record advisory pitfalls and decisions, merging occurrences under a workspace lock."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..storage import atomic_write_text
from .anchors import _build_anchors, _merge_anchors
from .files import (
    _checked_content,
    _control_text,
    _record_operation,
    _safe_control_path,
    _workspace_root,
)
from .lifecycle import verify_record_freshness
from .models import (
    DECISIONS_FILENAME,
    DEFAULT_HALF_LIFE_DAYS,
    LEGACY_DECISIONS_RELPATH,
    PITFALLS_FILENAME,
    SCHEMA_VERSION,
    _derive_id,
    _iso,
    _optional_text,
    _redact,
    _redact_list,
    _redact_output,
    _require_text,
    _str_list,
    _updated_stamp,
    _utc_now,
    _validate_record_id,
    _validate_scope,
    normalize_expires_at,
)
from .similarity import _find_pitfall_match
from .store import _read_store, _save_records


def record_pitfall(
    workspace: Path | str,
    *,
    title: str,
    symptom: str,
    prevention_rule: str,
    root_cause: str = "",
    scope: Sequence[str] | str | None = None,
    anchors: Sequence[object] | None = None,
    terms: Sequence[str] | str | None = None,
    expires_at: str | date | datetime | None = None,
    pitfall_id: str | None = None,
    dry_run: bool = False,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Merge an occurrence by explicit ID or compatible scope and bilingual similarity.

    Recurrence strengthens a reminder without accepting changes to its source anchors.
    """
    root = _workspace_root(workspace)
    moment = _utc_now(now)
    stamp = _iso(moment)
    title_text = _redact(_require_text(title, "title"))
    symptom_text = _redact(_require_text(symptom, "symptom"))
    rule_text = _redact(_require_text(prevention_rule, "prevention_rule"))
    cause_text = _redact(_optional_text(root_cause, "root_cause"))
    scope_list = _validate_scope(scope, redact=True)
    terms_list = _redact_list(_str_list(terms, "terms"))
    expiry = normalize_expires_at(expires_at)
    if pitfall_id is not None:
        _validate_record_id(pitfall_id, "pitfall_id")
    built_anchors = _build_anchors(root, anchors or [])
    initial: dict[str, Any] = {
        "id": pitfall_id or _derive_id("pitfall", title_text, symptom_text),
        "title": title_text,
        "symptom": symptom_text,
        "root_cause": cause_text,
        "prevention_rule": rule_text,
        "scope": scope_list,
        "anchors": built_anchors,
        "terms": terms_list,
    }

    def record_occurrence() -> dict[str, Any]:
        candidate = dict(initial)
        store = _read_store(root, PITFALLS_FILENAME)
        pitfalls = store.records
        match = _find_pitfall_match(pitfalls, candidate, pitfall_id)
        if match is None:
            used_ids = {p["id"] for p in pitfalls}
            base_id = candidate["id"]
            suffix = 2
            while candidate["id"] in used_ids:
                candidate["id"] = f"{base_id}-{suffix}"
                suffix += 1
            record: dict[str, Any] = {
                **candidate,
                "schema_version": SCHEMA_VERSION,
                "last_seen_at": stamp,
                "recurrence_count": 1,
                "expires_at": expiry,
                "status": "active",
                "created_at": stamp,
                "updated_at": stamp,
            }
            pitfalls.append(record)
            match_kind, similarity, reason = None, None, "no compatible match"
        else:
            index, match_kind, similarity, reason = match
            record = dict(pitfalls[index])
            record["recurrence_count"] += 1
            record["last_seen_at"] = _updated_stamp(record, moment)
            record["scope"] = list(dict.fromkeys([*record["scope"], *scope_list]))
            record["terms"] = list(dict.fromkeys([*record["terms"], *terms_list]))
            record["anchors"] = _merge_anchors(record["anchors"], built_anchors)
            if not record["root_cause"]:
                record["root_cause"] = cause_text
            if expiry is not None:
                record["expires_at"] = expiry
            record["updated_at"] = record["last_seen_at"]
            pitfalls[index] = record

        if record["recurrence_count"] >= 2 and record["status"] == "active":
            record["status"] = "advisory_reminder"
        view = verify_record_freshness(root, record, now=moment, half_life_days=half_life_days)
        _save_records(root, store, dry_run=dry_run)

        view["dry_run"] = dry_run
        view["source"] = f".repobrain/{PITFALLS_FILENAME}"
        view.update(match_score=similarity or 0.0, match_reason=reason)
        view["recording"] = {
            "action": "created" if match is None else "merged",
            "match": match_kind,
            "similarity": similarity if match_kind == "similarity" else None,
        }
        return _redact_output(view)

    return _record_operation(root, dry_run, record_occurrence)


def _legacy_log_content(root: Path, moment: datetime, record_id: str, decision: str, rationale: str) -> str:
    """Mirror a decision into ``decisions/log.md`` using ``rb log-decision``'s format."""
    existing = _control_text(root, LEGACY_DECISIONS_RELPATH)
    stamp = moment.strftime("%Y-%m-%d %H:%M:%S UTC")
    block = (
        f"\n## {stamp}\n<!-- repobrain:decision:{record_id} -->\n\n"
        f"**Decision:** {decision}\n\n**Rationale:** {rationale}\n"
    )
    return _checked_content(existing + block, LEGACY_DECISIONS_RELPATH)


def record_decision(
    workspace: Path | str,
    *,
    decision: str,
    rationale: str,
    title: str | None = None,
    invariants: Sequence[str] | str | None = None,
    scope: Sequence[str] | str | None = None,
    anchors: Sequence[object] | None = None,
    expires_at: str | date | datetime | None = None,
    decision_id: str | None = None,
    also_append_log_md: bool = True,
    dry_run: bool = False,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create or update (upsert by id) a decision in ``decisions.jsonl``.

    Without ``decision_id`` the id is derived deterministically from title and
    decision text, so re-recording the same decision updates it.  Updates
    replace text fields and any list argument that is not ``None`` and keep
    ``created_at``.  New decisions are mirrored into the legacy
    ``decisions/log.md`` when ``also_append_log_md`` is true (updates are not,
    to avoid duplicate log entries).

    Returns:
        The verified decision view plus ``recording = {"action":
        "created"|"updated", "log_md": ".repobrain/decisions/log.md"|None}``.
    """
    root = _workspace_root(workspace)
    moment = _utc_now(now)
    stamp = _iso(moment)
    decision_text = _redact(_require_text(decision, "decision"))
    rationale_text = _redact(_require_text(rationale, "rationale"))
    title_text = _redact(_optional_text(title, "title") or decision_text.splitlines()[0].strip()[:80])
    if decision_id is not None:
        _validate_record_id(decision_id, "decision_id")
    record_id = decision_id or _derive_id("decision", title_text, decision_text)
    expiry = normalize_expires_at(expires_at)
    invariants_list = None if invariants is None else _redact_list(_str_list(invariants, "invariants"))
    scope_list = None if scope is None else _validate_scope(scope, redact=True)
    built_anchors = None if anchors is None else _build_anchors(root, anchors)

    def record_occurrence() -> dict[str, Any]:
        log_md: str | None = None
        store = _read_store(root, DECISIONS_FILENAME)
        decisions = store.records
        index = next((i for i, d in enumerate(decisions) if d["id"] == record_id), None)
        if index is None:
            record: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "recurrence_count": 1,
                "id": record_id,
                "title": title_text,
                "decision": decision_text,
                "rationale": rationale_text,
                "invariants": invariants_list or [],
                "scope": scope_list or [],
                "anchors": built_anchors or [],
                "expires_at": expiry,
                "status": "active",
                "created_at": stamp,
                "updated_at": stamp,
            }
            decisions.append(record)
        else:
            record = dict(decisions[index])
            record["recurrence_count"] += 1
            record.update({"title": title_text, "decision": decision_text, "rationale": rationale_text})
            for key, value in (
                ("invariants", invariants_list),
                ("scope", scope_list),
                ("anchors", built_anchors),
            ):
                if value is not None:
                    record[key] = value
            if expires_at is not None:
                record["expires_at"] = expiry
            if built_anchors is not None and record["status"] == "needs_review":
                record["status"] = "active"
            record["updated_at"] = _updated_stamp(record, moment)
            decisions[index] = record
        view = verify_record_freshness(root, record, now=moment, half_life_days=half_life_days)
        if index is None and also_append_log_md:
            log_md = f".repobrain/{LEGACY_DECISIONS_RELPATH}"
            content = _legacy_log_content(root, moment, record_id, decision_text, rationale_text)
        _save_records(root, store, dry_run=dry_run)
        if log_md and not dry_run:
            atomic_write_text(_safe_control_path(root, LEGACY_DECISIONS_RELPATH), content, newline="")

        view["dry_run"] = dry_run
        view["source"] = f".repobrain/{DECISIONS_FILENAME}"
        view["recording"] = {"action": "created" if index is None else "updated", "log_md": log_md}
        return _redact_output(view)

    return _record_operation(root, dry_run, record_occurrence)
