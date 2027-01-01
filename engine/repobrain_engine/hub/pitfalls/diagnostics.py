"""Report store errors, source drift, duplicate lessons and decision log alignment without writing."""

from __future__ import annotations

import math
from datetime import datetime
from itertools import combinations, islice
from pathlib import Path
from typing import Any

from ..living_anchors import AnchorSource
from . import store as record_store
from .anchors import _production_anchors
from .files import _read_snapshot, _safe_control_path, _workspace_root
from .lifecycle import verify_record_freshness
from .markdown import _aligned_decisions, load_legacy_decisions_md, load_rules_md
from .models import (
    DECISIONS_FILENAME,
    DEFAULT_HALF_LIFE_DAYS,
    LEGACY_DECISIONS_RELPATH,
    LOW_CONFIDENCE,
    MAX_DUPLICATE_PAIRS,
    PITFALLS_FILENAME,
    RULES_FILENAME,
    SCHEMA_VERSION,
    SIMILARITY_THRESHOLD,
    LivingKnowledgeError,
    _redact,
    _redact_output,
    _timestamp,
    _utc_now,
)
from .similarity import _similarity


def diagnose_living_knowledge(
    workspace: Path | str,
    *,
    now: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> dict[str, Any]:
    """Inspect stores without taking a write lock, changing files or exposing record bodies."""
    root = _workspace_root(workspace)

    def snapshot():
        stores = [
            record_store._read_store(root, name, diagnose=True)
            for name in (PITFALLS_FILENAME, DECISIONS_FILENAME)
        ]
        files, legacy = {}, {}
        for name, loader in (
            (RULES_FILENAME, load_rules_md),
            (LEGACY_DECISIONS_RELPATH, load_legacy_decisions_md),
        ):
            info = {"present": True, "errors": []}
            files[name] = info
            try:
                info["present"] = _safe_control_path(root, name).exists()
                legacy[name] = loader(root)
            except (OSError, UnicodeError, LivingKnowledgeError) as exc:
                info["errors"].append({"line": None, "message": _redact(str(exc))})
        return stores, files, legacy

    stores, files, legacy = _read_snapshot(root, snapshot)
    moment = _utc_now(now)
    pitfalls, decisions = stores
    clock_skew = []
    freshness = {"active": 0, "needs_review": 0, "expired": 0, "advisory_reminder": 0}
    anchor_counts = {"current": 0, "changed": 0, "missing": 0, "unreadable": 0}
    anchor_issues = []
    low_confidence, decayed = [], []
    sources: dict[str, AnchorSource] = {}
    for store in (pitfalls, decisions):
        for record in store.records:
            try:
                record["anchors"] = _production_anchors(record["anchors"])
                view = verify_record_freshness(
                    root, record, now=moment, half_life_days=half_life_days, _sources=sources
                )
            except (OSError, LivingKnowledgeError, RuntimeError) as exc:
                store.error(f"{record['id']}: {exc}")
                continue
            anchor_counts["current"] += len(record["anchors"]) - len(view["drift"])
            for drift in view["drift"]:
                anchor_counts[drift["reason"]] += 1
                anchor_issues.append(
                    {
                        "kind": "pitfall" if store is pitfalls else "decision",
                        "id": _redact(record["id"]),
                        **_redact_output(drift),
                    }
                )
            future = [
                key
                for key in ("created_at", "updated_at", "last_seen_at")
                if key in record and _timestamp(record[key]) > moment
            ]
            if future:
                clock_skew.append({"file": store.path.name, "id": _redact(record["id"]), "fields": future})
            freshness[view["status"]] += 1
            summary = {
                "file": store.path.name,
                "id": _redact(record["id"]),
                "confidence": view["confidence"],
                "decay_factor": view["decay_factor"],
            }
            if view["confidence"] < LOW_CONFIDENCE:
                low_confidence.append(summary)
            if view["decay_factor"] <= 0.5:
                decayed.append(summary)

    duplicates = []
    truncated = math.comb(len(pitfalls.records), 2) > MAX_DUPLICATE_PAIRS
    for left, right in islice(combinations(pitfalls.records, 2), MAX_DUPLICATE_PAIRS):
        score, reason = _similarity(left, right)
        if score >= SIMILARITY_THRESHOLD:
            duplicates.append(
                {
                    "ids": [_redact(left["id"]), _redact(right["id"])],
                    "match_score": score,
                    "match_reason": reason,
                }
            )

    for store in stores:
        files[store.path.name] = {
            "present": store.present,
            "schema_versions": sorted(store.versions),
            "migration_needed": bool(store.upgrades),
            "valid_records": len(store.records),
            "errors": store.errors,
            "errors_truncated": store.errors_truncated,
        }
    files[RULES_FILENAME]["nonempty"] = bool(legacy.get(RULES_FILENAME))
    matched, legacy_only = _aligned_decisions(decisions.records, legacy.get(LEGACY_DECISIONS_RELPATH, []))
    alignment = {
        "rules_present": files[RULES_FILENAME]["present"],
        "log_present": files[LEGACY_DECISIONS_RELPATH]["present"],
        "matched": len(matched),
        "legacy_only": [_redact(d["id"]) for d in legacy_only],
        "structured_only": [_redact(d["id"]) for d in decisions.records if d["id"] not in matched],
    }
    migration_needed = any(store.upgrades for store in stores)
    errors = any(info["errors"] for info in files.values())
    warning = (
        freshness["expired"]
        or freshness["needs_review"]
        or anchor_issues
        or migration_needed
        or truncated
        or clock_skew
        or low_confidence
        or decayed
        or duplicates
        or alignment["legacy_only"]
        or alignment["structured_only"]
        or (alignment["rules_present"] and not files[RULES_FILENAME]["nonempty"])
    )
    return {
        "status": "error" if errors else "warning" if warning else "ok",
        "store_present": any(info["present"] for info in files.values()),
        "schema_version": SCHEMA_VERSION,
        "migration_needed": migration_needed,
        "anchor_counts": anchor_counts,
        "anchor_issues": anchor_issues,
        "files": files,
        "freshness": freshness,
        "low_confidence": low_confidence,
        "decayed": decayed,
        "near_duplicates": duplicates,
        "duplicate_checks_truncated": truncated,
        "clock_skew": clock_skew,
        "legacy": alignment,
    }
