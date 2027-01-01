"""Verify freshness, decay confidence with age, and rebaseline reviewed source changes."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..living_anchors import AnchorSource
from . import store
from .anchors import _build_anchors, _check_anchor, _production_anchors
from .files import _record_operation, _store_lock, _workspace_root
from .models import (
    _DATE_ONLY_RE,
    DECISIONS_FILENAME,
    DEFAULT_HALF_LIFE_DAYS,
    PITFALLS_FILENAME,
    RecordKind,
    _parse_expiry,
    _redact_output,
    _timestamp,
    _updated_stamp,
    _utc_now,
    _validate_record_id,
)


def _confidence(view: Mapping[str, Any], now: datetime, half_life_days: float) -> dict[str, Any]:
    """A first report starts at 0.65, a second at 0.85. Drift retains 40% of evidence."""
    if (
        isinstance(half_life_days, bool)
        or not isinstance(half_life_days, (int, float))
        or not math.isfinite(half_life_days)
        or half_life_days <= 0
    ):
        raise ValueError("half_life_days must be finite and positive.")
    timestamp = view.get("last_seen_at") or view["updated_at"]
    if view.get("legacy"):
        # Legacy headings are free text. Unknown dates cannot establish recency.
        try:
            if _DATE_ONLY_RE.fullmatch(timestamp):
                seen = datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
            else:
                seen = _timestamp(timestamp.replace(" UTC", "+00:00"))
        except (ValueError, OverflowError):
            seen = None
    else:
        seen = _timestamp(timestamp)
    age = max(0.0, (now - seen).total_seconds() / 86400) if seen else None
    decay = 0.5 ** (age / half_life_days) if age is not None else 0.0
    count = view.get("recurrence_count", 1)
    if type(count) is not int or count < 1:
        raise ValueError("recurrence_count must be a positive integer.")
    base = (0.65, 0.85, 0.95, 1.0)[min(count, 4) - 1]
    freshness = 0.0 if view["is_expired"] else 0.4 if view["is_drifted"] else 1.0
    confidence = round(base * decay * freshness, 6)
    return {"confidence": confidence, "decay_factor": round(decay, 6)}


def verify_record_freshness(
    workspace: Path | str,
    record: Mapping[str, Any],
    *,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    now: datetime | None = None,
    _sources: dict[str, AnchorSource] | None = None,
) -> dict[str, Any]:
    """Verify a copy, giving expiry precedence over source drift and the stored status."""
    root = _workspace_root(workspace)
    moment = _utc_now(now)
    view = dict(record)
    base_status = str(record.get("base_status") or record.get("status") or "active")
    sources = _sources if _sources is not None else {}
    anchors = [dict(a) for a in record.get("anchors") or []]
    if anchors:
        view["anchors"] = anchors
    drift = []
    for anchor in anchors:
        if issue := _check_anchor(root, anchor, sources):
            drift.append(issue)
    reasons = [d["detail"] for d in drift]
    if base_status == "needs_review":
        reasons.append("marked needs_review in the store")
    expires_at = record.get("expires_at")
    is_expired = base_status == "expired"
    if expires_at and not is_expired:
        expiry = _parse_expiry(expires_at)
        is_expired = moment >= expiry if isinstance(expiry, datetime) else moment.date() > expiry
    is_drifted = bool(reasons)
    if is_expired:
        status = "expired"
    elif is_drifted:
        status = "needs_review"
    else:
        status = base_status
    view.update(
        {
            "base_status": base_status,
            "status": status,
            "is_expired": is_expired,
            "is_drifted": is_drifted,
            "is_fresh": not is_expired and not is_drifted,
            "drift": drift,
            "drift_reasons": reasons,
        }
    )
    view.update(_confidence(view, moment, half_life_days))
    return view


def _load_records(
    workspace: Path | str,
    filename: str,
    now: datetime | None,
    verify: bool,
    half_life_days: float,
) -> list[dict[str, Any]]:
    root = _workspace_root(workspace)
    records = store._read_store(root, filename).records
    if not verify:
        return _redact_output(records)
    moment = _utc_now(now)
    sources: dict[str, AnchorSource] = {}
    return _redact_output(
        [
            {
                **verify_record_freshness(
                    root, r, now=moment, half_life_days=half_life_days, _sources=sources
                ),
                "source": f".repobrain/{filename}",
            }
            for r in records
        ]
    )


def load_pitfalls(
    workspace: Path | str,
    *,
    now: datetime | None = None,
    verify: bool = True,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> list[dict[str, Any]]:
    """Read validated pitfalls in file order, adding freshness and source when verify is true."""
    return _load_records(workspace, PITFALLS_FILENAME, now, verify, half_life_days)


def load_decisions(
    workspace: Path | str,
    *,
    now: datetime | None = None,
    verify: bool = True,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> list[dict[str, Any]]:
    """Load ``.repobrain/decisions.jsonl`` (same contract as :func:`load_pitfalls`)."""
    return _load_records(workspace, DECISIONS_FILENAME, now, verify, half_life_days)


def _refresh_anchors(root: Path, record: dict, moment: datetime) -> None:
    record["anchors"] = _build_anchors(root, record["anchors"])
    if record["status"] == "needs_review":
        record["status"] = (
            "advisory_reminder"
            if record.get("recurrence_count", 1) >= 2 and "symptom" in record
            else "active"
        )
    record["updated_at"] = _updated_stamp(record, moment)
    if "last_seen_at" in record:
        record["last_seen_at"] = record["updated_at"]


def rebaseline_stale_anchors(
    workspace: Path | str,
    *,
    record_id: str | None = None,
    all_stale: bool = False,
    kind: RecordKind | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate every selected refactor before replacing any store. Skip unchanged records."""
    if (record_id is not None) == all_stale:
        raise ValueError("Select exactly one of --id or --all-stale.")
    if kind not in (None, "pitfall", "decision"):
        raise ValueError("--kind must be pitfall or decision.")
    if record_id is not None:
        _validate_record_id(record_id, "id")
    root = _workspace_root(workspace)
    if not root.is_dir():
        raise ValueError(f"Workspace is not a directory: {root}")
    moment = _utc_now(now)

    def plan_and_apply():
        changes = []
        affected = []
        found = False
        for category, filename in (("pitfall", PITFALLS_FILENAME), ("decision", DECISIONS_FILENAME)):
            if kind and category != kind:
                continue
            current = store._read_store(root, filename)
            before = len(changes)
            for record in current.records:
                if record_id is not None:
                    if record["id"] != record_id:
                        continue
                    if found:
                        raise ValueError(f"Ambiguous id {record_id!r}. Specify --kind.")
                    found = True
                production = _production_anchors(record["anchors"])
                drift = verify_record_freshness(root, {**record, "anchors": production}, now=moment)["drift"]
                if not drift:
                    continue
                _refresh_anchors(root, record, moment)
                changes.append({"id": record["id"], "kind": category, "anchors": drift})
            if len(changes) > before:
                store._save_records(root, current, dry_run=True)
                affected.append(current)
        if record_id is not None and not found:
            raise ValueError(f"Unknown record id {record_id!r}.")
        if not dry_run:
            for current in affected:
                store._save_records(root, current)
        return {
            "dry_run": dry_run,
            "changes": _redact_output(changes),
            "updated": 0 if dry_run else len(changes),
        }

    return _record_operation(root, dry_run, plan_and_apply)


def rebaseline_anchors(
    workspace: Path | str,
    record_id: str,
    *,
    kind: RecordKind,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Accept a reviewed source change after validating every quote and symbol again."""
    if kind not in ("pitfall", "decision"):
        raise ValueError(f"kind must be 'pitfall' or 'decision', got {kind!r}.")
    root = _workspace_root(workspace)
    moment = _utc_now(now)
    filename = PITFALLS_FILENAME if kind == "pitfall" else DECISIONS_FILENAME
    with _store_lock(root):
        current = store._read_store(root, filename)
        records = current.records
        index = next((i for i, r in enumerate(records) if r["id"] == record_id), None)
        if index is None:
            raise KeyError(f"No {kind} with id {record_id!r} in .repobrain/{filename}.")
        record = records[index]
        _refresh_anchors(root, record, moment)
        store._save_records(root, current)
    view = verify_record_freshness(root, record, now=moment)
    view["source"] = f".repobrain/{filename}"
    return _redact_output(view)
