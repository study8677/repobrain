"""Define advisory records and normalize their fields, timestamps and expiry dates."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal, TypedDict

from .._utils import redact_secrets

SCHEMA_VERSION = 2
PITFALLS_FILENAME = "pitfalls.jsonl"
DECISIONS_FILENAME = "decisions.jsonl"
RULES_FILENAME = "rules.md"
LEGACY_DECISIONS_RELPATH = "decisions/log.md"
LOCK_FILENAME = "living_knowledge.lock"

PITFALL_STATUSES = frozenset({"active", "needs_review", "expired", "advisory_reminder"})
DECISION_STATUSES = frozenset({"active", "needs_review", "expired"})
SIMILARITY_THRESHOLD = 0.6
DEFAULT_HALF_LIFE_DAYS = 90.0
LOW_CONFIDENCE = 0.5
MIN_QUERY_SCORE = 2
MAX_GLOB_CHARS = 4096
MAX_SCAN_BYTES = 2_000_000
MAX_STORE_BYTES = 10_000_000
MAX_DIAGNOSTIC_ERRORS = 100
MAX_DUPLICATE_PAIRS = 10_000
DEFAULT_MAX_RULES_CHARS = 8000
PitfallStatus = Literal["active", "needs_review", "expired", "advisory_reminder"]
DecisionStatus = Literal["active", "needs_review", "expired"]
RecordKind = Literal["pitfall", "decision"]


class LivingKnowledgeError(ValueError):
    """Living knowledge is invalid or its store is inconsistent."""


class _SymbolMetadata(TypedDict, total=False):
    declaration: dict[str, Any]


class Anchor(_SymbolMetadata):
    file: str  # workspace-relative POSIX path
    line: int | None  # inclusive 1-based start line (EvidenceSpan.start_line)
    end_line: int | None  # inclusive 1-based end line (EvidenceSpan.end_line)
    quote: str  # excerpt that must appear in the anchored range at record time
    symbol: str  # identifier that must appear in the anchored range at record time
    sha256: str  # SHA-256 of the whole file (CRLF normalised) at record time


class PitfallRecord(TypedDict):
    schema_version: int
    id: str
    title: str
    symptom: str
    root_cause: str
    prevention_rule: str
    scope: list[str]
    anchors: list[Anchor]
    terms: list[str]
    recurrence_count: int
    last_seen_at: str
    expires_at: str | None
    status: PitfallStatus
    created_at: str
    updated_at: str


class DecisionRecord(TypedDict):
    schema_version: int
    id: str
    title: str
    decision: str
    rationale: str
    recurrence_count: int
    invariants: list[str]
    scope: list[str]
    anchors: list[Anchor]
    expires_at: str | None
    status: DecisionStatus
    created_at: str
    updated_at: str


class DriftDetail(TypedDict):
    file: str
    reason: str  # "changed" | "missing" | "unreadable"
    expected_sha256: str
    actual_sha256: str | None
    detail: str


_DATE_ONLY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime.")
    return now.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def _expiry_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise ValueError("Invalid expires_at: datetimes must include a timezone ('Z' or '+HH:MM').")
    try:
        return moment.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError("Invalid expires_at: UTC instant is out of range.") from None


def _parse_expiry(expires_at: str) -> date | datetime:
    """Keep inclusive calendar days distinct from exact UTC instants."""
    text = str(expires_at).strip()
    if _DATE_ONLY_RE.fullmatch(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            raise ValueError(f"Invalid expires_at {text!r}: not a real calendar date.") from None
    raw = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError(
            f"Invalid expires_at {text!r}: expected 'YYYY-MM-DD' or an ISO-8601 "
            "datetime with timezone such as '2026-12-31T00:00:00Z'."
        ) from None
    return _expiry_utc(moment)


def expiry_cutoff(expires_at: str) -> datetime | None:
    """First expired UTC instant, or None if midnight after the day is unrepresentable."""
    expiry = _parse_expiry(expires_at)
    if isinstance(expiry, datetime):
        return expiry
    if expiry == date.max:
        return None
    return datetime.combine(expiry + timedelta(days=1), time(), tzinfo=timezone.utc)


def normalize_expires_at(value: object) -> str | None:
    """Validate and normalise an ``expires_at`` input.

    ``None`` or an empty string mean "never expires".  Date-only inputs are kept
    as ``YYYY-MM-DD``; datetimes are normalised to UTC ISO-8601.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return _expiry_utc(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise ValueError(f"expires_at must be a string, date or datetime, not {type(value).__name__}.")  # noqa: TRY004 - invalid record data
    text = value.strip()
    if not text:
        return None
    return _parse_expiry(text).isoformat()


def _timestamp(value: str) -> datetime:
    moment = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    if moment.tzinfo is None:
        raise ValueError("Expected a timezone-aware timestamp.")
    return moment.astimezone(timezone.utc)


def _updated_stamp(record: Mapping[str, Any], moment: datetime) -> str:
    fields = ("created_at", "updated_at", "last_seen_at")
    return _iso(max(moment, *(_timestamp(record[key]) for key in fields if key in record)))


_MAX_ID_LENGTH = 128
_ID_RE = re.compile(rf"[A-Za-z0-9][A-Za-z0-9._-]{{0,{_MAX_ID_LENGTH - 1}}}")


def _squash(text: str) -> str:
    return " ".join(text.split())


def _validate_text_encoding(value: object, where: str) -> None:
    """JSON escapes can decode to strings that cannot be written as UTF-8."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise LivingKnowledgeError(f"{where}: invalid Unicode surrogate.") from None
        if "\x00" in value:
            raise LivingKnowledgeError(f"{where}: contains a NUL byte.")
    elif isinstance(value, dict):
        for name, item in value.items():
            _validate_text_encoding(name, f"{where} field name")
            _validate_text_encoding(item, f"{where}.{name}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_text_encoding(item, f"{where}[{index}]")


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string.")
    _validate_text_encoding(value, field)
    return value.strip()


def _optional_text(value: object, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string.")  # noqa: TRY004 - invalid record data
    return value.strip()


def _str_list(values: object, field: str, *, case_insensitive: bool = False) -> list[str]:
    """Normalise ``None | str | Iterable[str]`` to a de-duplicated list."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, Iterable) or isinstance(values, Mapping):
        raise ValueError(f"{field} must be a string or a list of strings.")  # noqa: TRY004 - invalid record data
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            raise ValueError(f"{field} entries must be strings, got {type(item).__name__}.")  # noqa: TRY004 - invalid record data
        text = item.strip()
        key = text.casefold() if case_insensitive else text
        if text and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def _validate_id(value: str, field: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(
            f"{field} {value!r} is invalid: use 1-{_MAX_ID_LENGTH} characters of letters, digits, '.', '_' or '-'."
        )
    return value


def _derive_id(prefix: str, title: str, body: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:48].strip("-")
    digest = hashlib.sha256(f"{title}\n{body}".encode()).hexdigest()[:8]
    return f"{slug}-{digest}" if slug else f"{prefix}-{digest}"


def _redact(value: str) -> str:
    return redact_secrets(value) if value else value


def _redact_output(value: Any) -> Any:
    """Sanitize nested public results after matching with the original IDs."""
    if isinstance(value, dict):
        return {key: _redact_output(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_output(item) for item in value]
    return _redact(value) if isinstance(value, str) else value


def _reject_secret(value: str, field: str) -> None:
    if value != _redact(value):
        raise ValueError(f"{field} appears to contain a secret; refusing to persist it.")


def _validate_record_id(value: str, field: str) -> None:
    if isinstance(value, str):
        _reject_secret(value, field)
    _validate_id(value, field)


def _redact_list(values: list[str]) -> list[str]:
    return list(dict.fromkeys(_redact(item) for item in values))


def _check_glob_lengths(entries: list[str], field: str) -> None:
    if any(len(entry) > MAX_GLOB_CHARS for entry in entries):
        raise LivingKnowledgeError(f"{field} entry exceeds {MAX_GLOB_CHARS} characters.")


def _validate_scope(values: object, *, redact: bool = False) -> list[str]:
    """Any scope key can become a pattern during symmetric matching."""
    entries = _str_list(values, "scope")
    _check_glob_lengths(entries, "scope")
    if redact:
        entries = _redact_list(entries)
        # A short credential can expand to the longer redaction marker.
        _check_glob_lengths(entries, "scope")
    return entries
