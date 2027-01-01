"""Validate, migrate and atomically replace pitfall and decision JSONL stores."""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..storage import atomic_write_text, control_root
from .anchors import _validate_stored_anchor
from .files import (
    _check_cancellation,
    _checked_content,
    _read_control_bytes,
    _read_snapshot,
    _safe_control_path,
    _store_lock,
    _workspace_root,
)
from .models import (
    DECISION_STATUSES,
    DECISIONS_FILENAME,
    MAX_DIAGNOSTIC_ERRORS,
    PITFALL_STATUSES,
    PITFALLS_FILENAME,
    SCHEMA_VERSION,
    DecisionRecord,
    LivingKnowledgeError,
    PitfallRecord,
    _optional_text,
    _redact,
    _require_text,
    _str_list,
    _timestamp,
    _utc_now,
    _validate_id,
    _validate_scope,
    _validate_text_encoding,
    normalize_expires_at,
)


def _validate_common(root: Path, raw: dict, where: str, statuses: frozenset[str]) -> dict[str, Any]:
    try:
        record_id = _validate_id(raw.get("id"), "id")  # type: ignore[arg-type]
        title = _require_text(raw.get("title"), "title")
        status = raw.get("status")
        if not isinstance(status, str) or status not in statuses:
            raise ValueError(f"status must be one of {sorted(statuses)}, got {status!r}.")
        created_at = _require_text(raw.get("created_at"), "created_at")
        updated_at = _require_text(raw.get("updated_at"), "updated_at")
        _timestamp(created_at)
        _timestamp(updated_at)
        count = raw.get("recurrence_count", 1)
        if type(count) is not int or count < 1:
            raise ValueError("recurrence_count must be a positive integer.")
        expires_at = normalize_expires_at(raw.get("expires_at"))
        scope = _validate_scope(raw.get("scope"))
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: {exc}") from None
    anchors_raw = raw.get("anchors", [])
    if not isinstance(anchors_raw, list):
        raise LivingKnowledgeError(f"{where}: anchors must be a list.")
    anchors = [_validate_stored_anchor(root, item, where) for item in anchors_raw]
    return {
        "id": record_id,
        "recurrence_count": count,
        "title": title,
        "scope": scope,
        "anchors": anchors,
        "expires_at": expires_at,
        "status": status,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _validate_pitfall(root: Path, raw: dict, where: str) -> PitfallRecord:
    common = _validate_common(root, raw, where, PITFALL_STATUSES)
    try:
        symptom = _require_text(raw.get("symptom"), "symptom")
        prevention_rule = _require_text(raw.get("prevention_rule"), "prevention_rule")
        root_cause = _optional_text(raw.get("root_cause"), "root_cause")
        terms = _str_list(raw.get("terms"), "terms")
        last_seen = _require_text(raw.get("last_seen_at", common["updated_at"]), "last_seen_at")
        _timestamp(last_seen)
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: {exc}") from None
    return {
        "schema_version": SCHEMA_VERSION,
        **common,
        "symptom": symptom,
        "root_cause": root_cause,
        "prevention_rule": prevention_rule,
        "terms": terms,
        "last_seen_at": last_seen,
    }


def _validate_decision(root: Path, raw: dict, where: str) -> DecisionRecord:
    common = _validate_common(root, raw, where, DECISION_STATUSES)
    try:
        decision = _require_text(raw.get("decision"), "decision")
        rationale = _optional_text(raw.get("rationale"), "rationale")
        invariants = _str_list(raw.get("invariants"), "invariants")
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: {exc}") from None
    return {
        "schema_version": SCHEMA_VERSION,
        **common,
        "decision": decision,
        "rationale": rationale,
        "invariants": invariants,
    }


@dataclass
class _Store:
    path: Path
    content: str = ""
    records: list[dict] = field(default_factory=list)
    versions: set[int] = field(default_factory=set)
    upgrades: dict[int, dict] = field(default_factory=dict)
    errors: list[dict] = field(default_factory=list)
    errors_truncated: bool = False
    present: bool = False

    def error(self, message: str, line: int | None = None) -> None:
        if len(self.errors) >= MAX_DIAGNOSTIC_ERRORS:
            self.errors_truncated = True
        else:
            self.errors.append({"line": line, "message": _redact(message)})


def _schema(store: _Store, payload: dict, where: str) -> int:
    version = payload.get("schema_version", 1)
    if type(version) is int:
        store.versions.add(version)
    return _check_version(version, where)


def _check_version(version: object, where: str) -> int:
    if type(version) is not int or version < 1:
        raise LivingKnowledgeError(f"{where}: expected a positive integer schema_version.")
    if version > SCHEMA_VERSION:
        raise LivingKnowledgeError(
            f"{where}: unsupported schema_version {version} (maximum {SCHEMA_VERSION}). "
            "Upgrade RepoBrain before reading or modifying this store."
        )
    return version


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant {value}.")


def _read_store(
    root: Path,
    filename: str,
    *,
    diagnose: bool = False,
    proposed: str | None = None,
) -> _Store:
    """Validate JSONL, collecting per-line errors only when diagnostics are requested."""
    store = _Store(control_root(root) / filename)
    seen: set[str] = set()

    def issue(exc: Exception, line: int | None = None) -> None:
        message = _redact(str(exc))
        if not isinstance(exc, LivingKnowledgeError):
            location = f"{store.path}:{line}" if line else str(store.path)
            label = "malformed JSON" if isinstance(exc, json.JSONDecodeError) else "invalid store"
            message = _redact(f"{location}: {label}: {message}")
        if not diagnose:
            raise LivingKnowledgeError(message) from exc
        store.error(message, line)

    def add(record: dict, where: str) -> None:
        if record["id"] in seen:
            raise LivingKnowledgeError(f"{where}: duplicate id {record['id']!r}.")
        seen.add(record["id"])
        store.records.append(record)

    try:
        store.present = True
        if proposed is None:
            data = _read_control_bytes(_safe_control_path(root, filename))
        else:
            data = proposed.encode("utf-8")
    except FileNotFoundError:
        store.present = False
        return store
    except (OSError, LivingKnowledgeError) as exc:
        issue(exc)
        return store
    for lineno, line in enumerate(io.BytesIO(data), 1):
        if store.errors_truncated:
            break
        if not line.strip():
            continue
        where = f"{store.path}:{lineno}"
        try:
            payload = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant)
            if not isinstance(payload, dict):
                raise LivingKnowledgeError(f"{where}: record must be a JSON object.")
            _validate_text_encoding(payload, where)
            version = _schema(store, payload, where)
            # Older writers attached executable metadata. Keep the lesson and
            # back up the original JSONL before stripping that metadata on disk.
            legacy = False
            if filename == PITFALLS_FILENAME:
                legacy = "guardrail" in payload
                payload.pop("guardrail", None)
                if payload.get("status") == "graduated_to_guardrail":
                    payload["status"] = "advisory_reminder"
                    legacy = True
                record = _validate_pitfall(root, payload, where)
            else:
                record = _validate_decision(root, payload, where)
            add(record, where)
            if version < SCHEMA_VERSION or legacy:
                upgraded = {
                    **payload,
                    "schema_version": SCHEMA_VERSION,
                    "recurrence_count": record["recurrence_count"],
                }
                if filename == PITFALLS_FILENAME:
                    upgraded["last_seen_at"] = record["last_seen_at"]
                store.upgrades[lineno] = upgraded
        except (ValueError, OSError, OverflowError, RuntimeError) as exc:
            issue(exc, lineno)
    if store.upgrades and not store.errors:
        store.content = data.decode("utf-8")
    return store


def _backup_legacy(root: Path, stores: Sequence[_Store]) -> list[str]:
    """Protect both explicit migrations and implicit upgrades on ordinary writes."""
    backups = []
    stamp = _utc_now(None).strftime("%Y%m%dT%H%M%S%fZ")
    for store in stores:
        if store.upgrades:
            backup = _safe_control_path(root, "backups", f"{store.path.name}.{stamp}.bak")
            atomic_write_text(backup, store.content, newline="")
            backups.append(backup.relative_to(root).as_posix())
    return backups


def migrate_living_knowledge(workspace: Path | str, *, dry_run: bool = False) -> dict[str, Any]:
    """Validate all stores first, then snapshot every affected file before replacing any."""
    root = _workspace_root(workspace)
    if not root.is_dir():
        raise FileNotFoundError(f"Workspace is not a directory: {root}")

    def plan() -> list[tuple[_Store, str]]:
        stores = [_read_store(root, name) for name in (PITFALLS_FILENAME, DECISIONS_FILENAME)]
        pending = [(store, _migration_content(store)) for store in stores if store.upgrades]
        if pending:
            _safe_control_path(root, "backups", directory=True)
        return pending

    pending = _read_snapshot(root, plan)
    backups = []
    if pending and not dry_run:
        with _store_lock(root):
            pending = plan()
            backups = _backup_legacy(root, [store for store, _ in pending])
            for store, content in pending:
                atomic_write_text(_safe_control_path(root, store.path.name), content, newline="")
    changes = {
        store.path.name: {
            "lines": list(store.upgrades),
            "from_version": min(store.versions),
            "to_version": SCHEMA_VERSION,
        }
        for store, _ in pending
    }
    return {
        "dry_run": dry_run,
        "schema_version": SCHEMA_VERSION,
        "changes": changes,
        "files_changed": len(changes),
        "backups": backups,
    }


def _migration_content(store: _Store) -> str:
    lines = store.content.split("\n")
    for lineno, record in store.upgrades.items():
        lines[lineno - 1] = json.dumps(record, ensure_ascii=False, sort_keys=True)
    return _checked_content("\n".join(lines), store.path.name)


def _save_records(root: Path, store: _Store, *, dry_run: bool = False) -> None:
    """Preflight the complete replacement, including preview requests, under the store lock."""
    name = store.path.name
    content = _checked_content(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in store.records), name
    )
    _read_store(root, name, proposed=content)
    if dry_run:
        if store.upgrades:
            _safe_control_path(root, "backups", directory=True)
        return
    _check_cancellation(committing=True)
    _backup_legacy(root, [store])
    atomic_write_text(_safe_control_path(root, name), content, newline="")
