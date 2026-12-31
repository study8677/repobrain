"""Living project knowledge: pitfalls, decisions, rules and hard guardrails.

This module is the single source of truth shared by ``rb-context``,
``rb-ask``, the CLI/MCP surfaces and benchmarks for *living* project
knowledge that humans and agents record while working:

``.repobrain/pitfalls.jsonl``
    One JSON object per line describing a recurring mistake (symptom, root
    cause, prevention rule, scope, source anchors, recurrence count).
``.repobrain/decisions.jsonl``
    One JSON object per line describing an architectural decision with its
    rationale and invariants.
``.repobrain/guardrails.json``
    Deterministic list of hard guardrail rules.  A fresh, confident pitfall that recurs
    (``recurrence_count >= 2``) or that is recorded with an explicit guardrail
    spec *graduates* only with an executable matcher. Recurring prose
    remains an advisory reminder.
``.repobrain/rules.md`` / ``.repobrain/decisions/log.md``
    Human-authored rules and the legacy ``rb log-decision`` log, read for
    backward compatibility.

Freshness contract
------------------
Every anchor stores the SHA-256 of its source file at record time (CRLF is
normalised to LF before hashing so Windows ``autocrlf`` checkouts do not
report false drift). Explicit Python declarations also carry a position-free
AST digest so unrelated edits can relocate the verified span without a write.
Each verified read recomputes the file hashes and checks
``expires_at``.  The persisted ``status`` is the *base* status; verified
views expose the *effective* status in ``status`` with this precedence:

1. ``expired``       -- ``expires_at`` has passed (or the base status is
   ``expired``).  Date-only values (``YYYY-MM-DD``) stay valid through the
   end of that UTC day; datetimes must carry a timezone and expire at that
   instant.
2. ``needs_review``  -- an anchored declaration or file changed, went missing, or the
   base status is ``needs_review``.
3. the base status   -- ``graduated_to_guardrail``, ``advisory_reminder`` or ``active``.

Verified views always keep ``base_status``, ``was_graduated``, ``guardrail``,
``is_expired``, ``is_drifted``, ``is_fresh``, ``drift`` and ``drift_reasons``
so callers can never mistake a stale rule for a healthy one.  Drift is a
runtime verdict and is never written back by readers; use
:func:`rebaseline_anchors` after a human reviewed the changed source.

Malformed stores raise :class:`LivingKnowledgeError` naming the file and
line; nothing is skipped silently.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import stat
import subprocess
import sys
import tokenize
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from itertools import combinations, islice
from pathlib import Path, PurePosixPath
from threading import Event
from typing import (
    Any,
    Literal,
    TypedDict,
    TypeVar,
)

import regex as timed_regex
from pydantic import ValidationError

if sys.version_info >= (3, 11):
    from re import _parser as regex_parser
else:
    import sre_parse as regex_parser

from ._guardrail_index import MAX_SCAN_BYTES, StagedFiles
from ._guardrail_matchers import PYTHON_SUFFIXES, Source, match_regex
from ._source_paths import is_test_path
from ._utils import is_safe_path, redact_secrets, should_skip_dir
from .contracts import EvidenceSpan
from .guardrail_coverage import (
    CoverageStatus,
    RuleCoverageRecord,
    compute_guardrail_gate_outcome,
    summarize_coverage,
)
from .living_anchors import AnchorSource, validate_declaration
from .storage import (
    _release_lease_lock,
    _win_lock_file,
    atomic_write_text,
    control_root,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2
PITFALLS_FILENAME = "pitfalls.jsonl"
DECISIONS_FILENAME = "decisions.jsonl"
GUARDRAILS_FILENAME = "guardrails.json"
RULES_FILENAME = "rules.md"
LEGACY_DECISIONS_RELPATH = "decisions/log.md"
LOCK_FILENAME = "living_knowledge.lock"

PITFALL_STATUSES = frozenset({"active", "needs_review", "expired", "advisory_reminder", "graduated_to_guardrail"})
DECISION_STATUSES = frozenset({"active", "needs_review", "expired"})
GUARDRAIL_SOURCES = frozenset({"explicit", "derived", "manual"})
GUARDRAIL_RECURRENCE_THRESHOLD = 2
SIMILARITY_THRESHOLD = 0.6
DEFAULT_HALF_LIFE_DAYS = 90.0
PROMOTION_CONFIDENCE = 0.75
LOW_CONFIDENCE = 0.5
MIN_QUERY_SCORE = 2
MAX_PATTERN_CHARS = 1000
MAX_GLOB_CHARS = 4096
REGEX_TIMEOUT_SECONDS = 0.05
MAX_STORE_BYTES = 10_000_000
MAX_DIAGNOSTIC_ERRORS = 100
MAX_DUPLICATE_PAIRS = 10_000
DEFAULT_MAX_RULES_CHARS = 8000

PitfallStatus = Literal["active", "needs_review", "expired", "advisory_reminder", "graduated_to_guardrail"]
DecisionStatus = Literal["active", "needs_review", "expired"]
RecordKind = Literal["pitfall", "decision"]


class LivingKnowledgeError(ValueError):
    """Living knowledge is invalid or its store is inconsistent."""


# ---------------------------------------------------------------------------
# Typed record shapes (documentation for integrators; values are plain dicts)
# ---------------------------------------------------------------------------


class _SymbolMetadata(TypedDict, total=False):
    declaration: dict[str, Any]


class Anchor(_SymbolMetadata):
    file: str  # workspace-relative POSIX path
    line: int | None  # inclusive 1-based start line (EvidenceSpan.start_line)
    end_line: int | None  # inclusive 1-based end line (EvidenceSpan.end_line)
    quote: str  # excerpt that must appear in the anchored range at record time
    symbol: str  # identifier that must appear in the anchored range at record time
    sha256: str  # SHA-256 of the whole file (CRLF normalised) at record time


class Guardrail(TypedDict):
    id: str
    pitfall_id: str | None
    title: str
    matcher: str | None
    forbidden_calls: list[str]
    command: str | list[str] | None
    match_comments: bool
    forbidden_regex: str | None
    scope_glob: list[str]
    exclude_glob: list[str]
    case_sensitive: bool
    message: str
    ci_check_snippet: str
    source: str  # "explicit" | "derived" | "manual"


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
    guardrail: Guardrail | None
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


class GuardrailViolation(TypedDict):
    guardrail_id: str
    pitfall_id: str | None
    title: str
    file: str
    line: int
    snippet: str
    matcher: str
    actual_backend: str
    forbidden_regex: str | None
    prevention_rule: str
    message: str


class GuardrailCheckResult(TypedDict):
    status: Literal["PASS", "FAIL", "no_executable_guardrails", "coverage_gap", "uncovered_zero_files"]
    rule_coverage: list[dict[str, Any]]
    coverage_summary: dict[str, Any]
    passed: bool
    exit_code: int
    checked_guardrails: int
    checked_files: int
    violations: list[GuardrailViolation]
    warnings: list[str]


# ---------------------------------------------------------------------------
# Time and expiry helpers
# ---------------------------------------------------------------------------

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


# ---------------------------------------------------------------------------
# Locking, paths and hashing
# ---------------------------------------------------------------------------


def _safe_control_path(root: Path, *parts: str, directory: bool = False) -> Path:
    """Only ordinary files beneath real workspace control directories are allowed."""
    control = control_root(root)
    path = control.joinpath(*parts)
    if not path.is_relative_to(control) or ".." in path.parts:
        raise LivingKnowledgeError(f"Invalid control path: {path}")
    current = root
    existing_dir = root
    for part in path.relative_to(root).parts:
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        mode = info.st_mode
        if stat.S_ISLNK(mode) or (os.name == "nt" and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT):
            raise LivingKnowledgeError(f"Refusing symlink at {current}")
        if current != path or directory:
            if not stat.S_ISDIR(mode):
                raise LivingKnowledgeError(f"Expected a directory at {current}")
            existing_dir = current
        elif not stat.S_ISREG(mode):
            raise LivingKnowledgeError(f"Expected a regular file at {path}")
    # Resolve only existing directories. Windows realpath can retain a different
    # drive prefix if the lock file appears between its final-path lookups.
    if not is_safe_path(root, existing_dir):
        raise LivingKnowledgeError(f"Control path escapes the workspace: {path}")
    return path


def _read_control_bytes(path: Path) -> bytes:
    """Read a validated control path without blocking on a FIFO or trusting its size."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise LivingKnowledgeError(f"Expected a regular file at {path}")
        if info.st_size > MAX_STORE_BYTES:
            raise LivingKnowledgeError(f"{path} exceeds MAX_STORE_BYTES={MAX_STORE_BYTES}")
        data = stream.read(MAX_STORE_BYTES + 1)
    if len(data) > MAX_STORE_BYTES:
        raise LivingKnowledgeError(f"{path} exceeds MAX_STORE_BYTES={MAX_STORE_BYTES}")
    if b"\x00" in data:
        raise LivingKnowledgeError(f"{path} contains a NUL byte")
    return data


def _control_text(root: Path, name: str) -> str:
    path = _safe_control_path(root, name)
    try:
        return _read_control_bytes(path).decode("utf-8").replace("\r\n", "\n")
    except FileNotFoundError:
        return ""


@contextmanager
def _store_lock(root: Path, *, read_only: bool = False) -> Iterator[bool]:
    """Yield whether a lock was acquired. Readers never create the lock file."""
    if not read_only:
        # Validate the actual directory after mkdir, even if another writer
        # created it first. The lock file itself may be busy on Windows.
        _safe_control_path(root, directory=True).mkdir(parents=True, exist_ok=True)
    path = _safe_control_path(root, LOCK_FILENAME)
    flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if read_only:
        try:
            fd = os.open(path, os.O_RDONLY | flags)
        except FileNotFoundError:
            yield False
            return
    else:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LivingKnowledgeError(f"Expected a regular file at {path}")
        if os.name == "nt":
            _win_lock_file(fd, exclusive=not read_only, non_blocking=False)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_SH if read_only else fcntl.LOCK_EX)
        try:
            yield True
        finally:
            try:
                _release_lease_lock(fd)
            except OSError as exc:  # os.close below releases the lock regardless.
                logger.warning("Failed to release living-knowledge lock explicitly: %s", exc)
    finally:
        os.close(fd)


_T = TypeVar("_T")
_mutation_cancelled: ContextVar[Event | None] = ContextVar("mutation_cancelled", default=None)


@contextmanager
def cancellable_mutation(cancelled: Event) -> Iterator[None]:
    """Share a cancellation signal with this request's worker thread."""
    token = _mutation_cancelled.set(cancelled)
    try:
        yield
    finally:
        _mutation_cancelled.reset(token)


def _check_cancellation(*, committing: bool = False) -> None:
    cancelled = _mutation_cancelled.get()
    if cancelled is None:
        return
    if cancelled.is_set():
        raise LivingKnowledgeError("Request cancelled before the store update.")
    if committing:
        # This is the commit boundary. Finish all related writes, including
        # mirrors and later stores in a multi-store rebaseline, as one unit.
        _mutation_cancelled.set(None)


def _read_snapshot(root: Path, read: Callable[[], _T]) -> _T:
    """Retry a lockless checkout snapshot if its first writer started during the read."""
    with _store_lock(root, read_only=True) as locked:
        result = read()
        if locked or not _safe_control_path(root, LOCK_FILENAME).exists():
            return result
    with _store_lock(root, read_only=True) as locked:
        if not locked:
            raise LivingKnowledgeError("Living knowledge lock disappeared during snapshot.")
        return read()


def _record_operation(root: Path, dry_run: bool, operation: Callable[[], _T]) -> _T:
    if dry_run:
        return _read_snapshot(root, operation)
    with _store_lock(root):
        _check_cancellation()
        return operation()


def _workspace_root(workspace: Path | str) -> Path:
    return Path(workspace).expanduser().resolve()


def _resolve_inside(root: Path, raw: object, *, what: str) -> tuple[Path, str]:
    """Resolve ``raw`` below ``root`` and return ``(absolute, relative_posix)``."""
    text = str(raw if raw is not None else "")
    if not text.strip():
        raise ValueError(f"{what} path must not be empty.")
    if "\x00" in text:
        raise ValueError(f"{what} path contains a NUL byte: {text!r}")
    candidate = Path(text).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    resolved = candidate.resolve()
    if not is_safe_path(root, resolved):
        raise ValueError(f"{what} path escapes the workspace: {text!r}")
    relative = resolved.relative_to(root).as_posix()
    if relative in {"", "."}:
        raise ValueError(f"{what} path must name a file inside the workspace, not its root.")
    return resolved, relative


def file_sha256(path: Path) -> str:
    """Return the SHA-256 of a file with CRLF normalised to LF."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _squash(text: str) -> str:
    return " ".join(text.split())


def _region(text: str, line: int | None, end_line: int | None) -> str:
    if line is None:
        return text
    lines = text.splitlines()
    return "\n".join(lines[line - 1 : (end_line or line)])


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

_MAX_ID_LENGTH = 128
_ID_RE = re.compile(rf"[A-Za-z0-9][A-Za-z0-9._-]{{0,{_MAX_ID_LENGTH - 1}}}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ANCHOR_STRING_RE = re.compile(r"^(?P<file>.+?)(?::(?P<line>\d+)(?:-(?P<end>\d+))?)?$")
_TEST_ONLY_ANCHORS = "Test-only anchors are excluded. Supply at least one production source file."
_ANCHOR_INPUT_KEYS = frozenset(
    {"file", "path", "line", "start_line", "end_line", "quote", "excerpt", "symbol", "sha256", "declaration"}
)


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
    _validate_text_encoding(value, field)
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
        _validate_text_encoding(item, field)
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


def _guardrail_id(pitfall_id: str) -> str:
    """Preserve existing IDs that fit and distinguish long IDs sharing a prefix."""
    rule_id = f"guardrail-{pitfall_id}"
    if len(rule_id) > _MAX_ID_LENGTH:
        suffix = "-" + hashlib.sha256(pitfall_id.encode()).hexdigest()[:16]
        rule_id = rule_id[:_MAX_ID_LENGTH - len(suffix)] + suffix
    return _validate_id(rule_id, "guardrail id")


def _redact(value: str) -> str:
    return redact_secrets(value) if value else value


def _redact_output(value: Any) -> Any:
    """Sanitize nested public results after matching with the original IDs and patterns."""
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


def _int_line(value: object, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Anchor {field} must be an integer.")  # noqa: TRY004 - invalid record data
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"Anchor {field} must be an integer, got {value!r}.") from None
    if number < 1:
        raise ValueError(f"Anchor {field} must be >= 1, got {number}.")
    return number


def _build_anchors(root: Path, inputs: Sequence[object]) -> list[Anchor]:
    """An explicit test-only selection must never become an unanchored record."""
    sources: dict[str, AnchorSource] = {}
    anchors = [anchor for raw in inputs if (anchor := _build_anchor(root, raw, sources)) is not None]
    if inputs and not anchors:
        raise ValueError(_TEST_ONLY_ANCHORS)
    return anchors


def _production_anchors(anchors: list[Anchor]) -> list[Anchor]:
    """Filter legacy anchors before checking drift, without reading test files."""
    production = [anchor for anchor in anchors if not is_test_path(anchor["file"])]
    if anchors and not production:
        raise LivingKnowledgeError(_TEST_ONLY_ANCHORS)
    return production


def _build_anchor(root: Path, raw: object, sources: dict[str, AnchorSource]) -> Anchor | None:
    """Capture a production file's SHA-256, or exclude a test path before reading it.

    Accepts ``"path"``, ``"path:12"``, ``"path:12-20"``, an
    :class:`~repobrain_engine.hub.contracts.EvidenceSpan`, or a mapping with
    ``file``/``path``, ``line``/``start_line``, ``end_line``, ``quote``/``excerpt``
    and ``symbol``.  A supplied ``sha256`` is ignored and always recomputed.

    Raises:
        ValueError: Path escapes the workspace, bad line range, or the quote /
            symbol is not present in the anchored range.
        FileNotFoundError: The anchored file does not exist.
    """
    if isinstance(raw, EvidenceSpan):
        data: dict[str, Any] = {
            "file": raw.file,
            "line": raw.start_line,
            "end_line": raw.end_line,
            "quote": raw.excerpt,
        }
    elif isinstance(raw, str):
        match = _ANCHOR_STRING_RE.match(raw.strip())
        if match is None:
            raise ValueError(f"Invalid anchor {raw!r}.")
        data = {"file": match["file"], "line": match["line"], "end_line": match["end"]}
    elif isinstance(raw, Mapping):
        unknown = set(raw) - _ANCHOR_INPUT_KEYS
        if unknown:
            raise ValueError(f"Unknown anchor fields: {sorted(unknown)}")
        data = dict(raw)
    else:
        raise ValueError(f"Anchor must be a string, mapping or EvidenceSpan, not {type(raw).__name__}.")  # noqa: TRY004 - invalid record data

    resolved, relative = _resolve_inside(root, data.get("file") or data.get("path"), what="Anchor")
    if is_test_path(relative):
        return None
    if not resolved.exists():
        raise FileNotFoundError(f"Anchor file does not exist in the workspace: {relative}")
    if not resolved.is_file():
        raise ValueError(f"Anchor must reference a regular file: {relative}")

    line = _int_line(data.get("line", data.get("start_line")), "line")
    end_line = _int_line(data.get("end_line"), "end_line")
    if end_line is not None and line is None:
        raise ValueError(f"Anchor {relative}: end_line requires line.")
    if line is not None:
        end_line = end_line or line
        try:
            EvidenceSpan(file=relative, start_line=line, end_line=end_line)
        except ValidationError as exc:
            raise ValueError(f"Anchor {relative}: invalid line range {line}-{end_line}: {exc}") from None
    quote = _optional_text(data.get("quote", data.get("excerpt")), "Anchor quote")
    symbol = _optional_text(data.get("symbol"), "Anchor symbol")

    if relative not in sources:
        sources[relative] = AnchorSource(resolved.read_bytes())
    source = sources[relative]
    previous = data.get("declaration")
    if previous is not None:
        validate_declaration(previous, symbol)
        if resolved.suffix.lower() not in PYTHON_SUFFIXES:
            raise ValueError("Python declaration requires a Python source file.")
    span = None
    if symbol and resolved.suffix.lower() in PYTHON_SUFFIXES:
        span = source.resolve(symbol, line, end_line, previous)
        if span:
            _reject_secret(span["declaration"]["qualified_name"], "Anchor symbol")
        if previous:
            # Human rebaseline must resolve the same owner, even after a move.
            line, end_line = span["line"], span["end_line"]
    if line is not None or quote or symbol:
        text = source.data.decode("utf-8", errors="replace")
        line_count = len(text.splitlines())
        if line is not None and end_line is not None and end_line > line_count:
            raise ValueError(
                f"Anchor {relative}:{line}-{end_line} is outside the file ({line_count} lines)."
            )
        region = _region(text, line, end_line)
        where = f"{relative}:{line}-{end_line}" if line is not None else relative
        if quote and _squash(quote) not in _squash(region):
            raise ValueError(f"Anchor quote not found in {where}: {quote[:80]!r}")
        if span and quote and _squash(quote) not in _squash(_region(text, span["line"], span["end_line"])):
            if previous or line is None:
                raise ValueError(f"Anchor quote not found in declaration of {symbol!r}.")
            # An explicit range may cite both a definition and its use. Keep
            # the entire range under file validation, including the quote.
            span = None
        if symbol and not span and symbol not in region:
            raise ValueError(f"Anchor symbol {symbol!r} not found in {where}.")

    return {
        "file": relative,
        "line": line,
        "end_line": end_line,
        "quote": _redact(quote),
        "symbol": _redact(symbol),
        "sha256": source.sha256,
        **(span or {}),
    }


def anchor_to_evidence_span(anchor: Mapping[str, Any]) -> EvidenceSpan | None:
    """Convert a line-anchored record anchor to an :class:`EvidenceSpan`."""
    if anchor.get("line") is None:
        return None
    return EvidenceSpan(
        file=str(anchor["file"]),
        start_line=int(anchor["line"]),
        end_line=int(anchor.get("end_line") or anchor["line"]),
        excerpt=str(anchor.get("quote") or ""),
    )


def _anchor_key(anchor: Mapping[str, Any]) -> tuple[Any, ...]:
    if "declaration" in anchor:
        return (anchor["file"], anchor["declaration"]["qualified_name"])
    return (anchor["file"], anchor.get("line"), anchor.get("end_line"), anchor.get("symbol") or "")


def _merge_anchors(existing: list[Anchor], incoming: list[Anchor]) -> list[Anchor]:
    merged = {_anchor_key(a): a for a in existing}
    for anchor in incoming:
        # Recurrence does not constitute human review of changed source.
        merged.setdefault(_anchor_key(anchor), anchor)
    return list(merged.values())


# ---------------------------------------------------------------------------
# Bilingual tokenisation and similarity
# ---------------------------------------------------------------------------

_WORD_RE = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
_EN_STOPWORDS = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "by", "do", "does", "for", "from", "how",
        "in", "into", "is", "it", "its", "of", "on", "or", "that", "the", "this", "to",
        "was", "what", "when", "where", "which", "who", "why", "with",
    }
)
_CJK_STOPWORDS = frozenset(
    {"如何", "什么", "哪些", "怎么", "是否", "哪个", "这个", "一个", "我们", "可以", "需要", "时候"}
)


def text_features(text: str) -> set[str]:
    """Return English word tokens plus CJK character bigrams for matching."""
    features: set[str] = set()
    for word in _WORD_RE.findall(text.casefold()):
        if word.isascii():
            parts = [word, *[p for p in word.split("_") if p and p != word]]
            features.update(p for p in parts if len(p) >= 2 and p not in _EN_STOPWORDS)
        elif len(word) == 1:
            features.add(word)
        else:
            features.update(
                bigram
                for bigram in (word[i : i + 2] for i in range(len(word) - 1))
                if bigram not in _CJK_STOPWORDS
            )
    return features


def _dice(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return 2 * len(left & right) / (len(left) + len(right))


def _stem(word: str) -> str:
    """Light inflection normalization, keeping identifiers and CJK bigrams intact."""
    if not word.isascii() or "_" in word:
        return word
    if len(word) > 4 and word.endswith(("ies", "ied")):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    for ending in ("ing", "ed"):
        if word.endswith(ending) and len(word) >= len(ending) + 3:
            word = word[:-len(ending)]
            if word[-1] == word[-2] and word[-1] in "bdfgmnprt":
                word = word[:-1]
            break
    return word.removesuffix("e") if len(word) > 3 else word


def _features(text: str) -> tuple[set[str], set[str]]:
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", text)
    text = text.replace("_", " ").casefold()
    tokens = {_stem(word) for word in text_features(text)}
    compact = "".join(c for c in text if c.isalnum())
    if not tokens and compact:
        tokens.add(compact)
    size = min(3, len(compact))
    grams = {compact[i:i + size] for i in range(len(compact) - size + 1)} if size else set()
    return tokens, grams


def _affinity(left: Mapping[str, Any], right: Mapping[str, Any]) -> str | None:
    """File and symbol conflicts override a common broad scope or generated ID."""
    a, b = left.get("anchors") or [], right.get("anchors") or []
    if a and b:
        shared = {x["file"] for x in a} & {x["file"] for x in b}
        compatible = False
        for path in shared:
            ls, rs = [
                {x["symbol"] for x in group if x["file"] == path and x.get("symbol")}
                for group in (a, b)
            ]
            if ls & rs:
                return "same file and symbol"
            if not ls or not rs:
                compatible = True
        return "same file" if compatible else None
    left_keys, right_keys = _scope_keys(left), _scope_keys(right)
    if bool(left_keys) != bool(right_keys) and all(
        left.get(k, "") == right.get(k, "") for k in ("title", "symptom", "root_cause", "prevention_rule")
    ):
        return "identical text with global scope"
    if not _scopes_overlap(left_keys, right_keys):
        return None
    return "overlapping scope" if left_keys else "global"


def _similarity(left: Mapping[str, Any], right: Mapping[str, Any]) -> tuple[float, str]:
    affinity = _affinity(left, right)
    if affinity is None:
        return 0.0, "incompatible anchors or scope"
    fields = ("symptom", "root_cause", "prevention_rule", "title")
    combined = [set(), set()]
    grams = [set(), set()]
    scores = {}
    supporting_words = set()
    for key in fields:
        pairs = [_features(str(item.get(key) or "")) for item in (left, right)]
        for i, (words, chars) in enumerate(pairs):
            combined[i].update(words)
            grams[i].update(chars)
        scores[key] = _dice(pairs[0][0], pairs[1][0])
        if key in ("symptom", "prevention_rule"):
            supporting_words.update(pairs[0][0] & pairs[1][0])
    tokens, chars = _dice(*combined), _dice(*grams)
    weighted = 0.45 * scores["symptom"] + 0.35 * scores["prevention_rule"] + 0.20 * scores["title"]
    score = 0.75 * max(tokens, weighted) + 0.25 * chars
    # Location and a common cause alone cannot distinguish separate failures.
    overlap = max(scores["symptom"], scores["prevention_rule"])
    if overlap < 0.25 or (len(supporting_words) < 2 and overlap < 1.0):
        score = min(score, 0.5)
    elif len(combined[0] & combined[1]) >= 2:
        cause = scores["root_cause"]
        score = max(score, 0.45 * cause + 0.30 * overlap + 0.15 * tokens + 0.10 * chars)
        bonus = {"same file and symbol": 0.20, "same file": 0.12,
                 "overlapping scope": 0.07}.get(affinity, 0)
        score += bonus * (1 - score ** 3)
    reason = (f"{affinity}, token Dice {tokens:.2f}, trigram Dice {chars:.2f}, "
              f"root cause Dice {scores['root_cause']:.2f}")
    return round(min(score, 1.0), 4), reason


def pitfall_similarity(left: Mapping[str, Any], right: Mapping[str, Any]) -> float:
    """Score lexical and source evidence on a scale of zero to one."""
    return _similarity(left, right)[0]


def _scope_keys(record: Mapping[str, Any]) -> set[str]:
    keys = {item.strip().removeprefix("./").rstrip("/") for item in record.get("scope") or []}
    keys.update(anchor["file"] for anchor in record.get("anchors") or [])
    return {key for key in keys if key}


def _keys_overlap(left: str, right: str) -> bool:
    if left == right:
        return True
    for path, pattern in ((left, right), (right, left)):
        if len(pattern) > MAX_GLOB_CHARS:
            continue
        if ("*" in pattern or "?" in pattern) and glob_match(path, pattern):
            return True
    for sep in ("/", ".", "::"):
        if left.startswith(right + sep) or right.startswith(left + sep):
            return True
    return False


def _scopes_overlap(left: set[str], right: set[str]) -> bool:
    if not left and not right:
        return True  # Both global.
    return any(_keys_overlap(a, b) for a in left for b in right)


# ---------------------------------------------------------------------------
# Guardrail derivation and glob matching
# ---------------------------------------------------------------------------

_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_PLACEHOLDER_RE = re.compile(r"\x00(\d+)\x00")
_CLAUSE_SPLIT_RE = re.compile(r"[;；。，、\n!?！？]|[.,:](?=\s|$)")
_POLARITY_RE = re.compile(
    r"(?P<neg>\b(?:never|don't|do not|does not|must not|mustn't|should not|shouldn't|cannot|"
    r"can't|avoid|forbid|forbidden|disallow(?:ed)?|banned|not allowed|instead of|rather than|"
    r"no longer)\b|禁止|不要|避免|不得|不能|切勿|不允许|严禁|禁用)"
    r"|(?P<pos>\b(?:use|uses|prefer|always|must|should|replace with|instead)\b|改用|使用|应该|应当|必须|统一)",
    re.IGNORECASE,
)
_POS_AFTER_NEG_GAP = 16


def _negative_code_spans(text: str) -> list[str]:
    """Return backtick code spans that a sentence marks as forbidden."""
    spans: list[str] = []

    def _mask(match: re.Match[str]) -> str:
        spans.append(match.group(1).strip())
        return f"\x00{len(spans) - 1}\x00"

    masked = _BACKTICK_RE.sub(_mask, text)
    forbidden: list[str] = []
    for clause in _CLAUSE_SPLIT_RE.split(masked):
        events: list[tuple[int, int, str, int]] = []
        for match in _POLARITY_RE.finditer(clause):
            events.append((match.start(), match.end(), "neg" if match.group("neg") else "pos", -1))
        for match in _PLACEHOLDER_RE.finditer(clause):
            events.append((match.start(), match.end(), "code", int(match.group(1))))
        events.sort()
        polarity: str | None = None
        last_neg_end: int | None = None
        has_neg = has_pos = False
        codes: list[tuple[int, str | None]] = []
        for start, end, kind, index in events:
            if kind == "neg":
                polarity, last_neg_end, has_neg = "neg", end, True
            elif kind == "pos":
                # "do not use `x`" / "不要使用 `x`" keep the negative polarity.
                if polarity == "neg" and last_neg_end is not None and start - last_neg_end <= _POS_AFTER_NEG_GAP:
                    continue
                polarity, has_pos, last_neg_end = "pos", True, None
            else:
                codes.append((index, polarity))
                last_neg_end = None  # A code span closes the "negated verb" window.
        if not has_neg:
            continue
        for index, span_polarity in codes:
            if not has_pos or span_polarity == "neg":
                forbidden.append(spans[index])
    return [span for span in dict.fromkeys(forbidden) if span]


def _forbidden_spans(prevention_rule: str, symptom: str) -> list[str]:
    return _negative_code_spans(prevention_rule or "") or [
        span.strip() for span in _BACKTICK_RE.findall(symptom or "") if span.strip()
    ]


def derive_forbidden_regex(prevention_rule: str, symptom: str = "") -> str | None:
    """Derive a deterministic regex from backtick-quoted anti-patterns.

    Backtick spans in ``prevention_rule`` that a clause marks as forbidden
    (``never``/``do not``/``avoid``/``instead of``/``禁止``/``不要``...) win;
    otherwise every backtick span in ``symptom`` is used.  Returns ``None`` when
    no code pattern is quoted -- supply ``forbidden_regex`` explicitly then.
    """
    spans = _forbidden_spans(prevention_rule, symptom)
    if not spans:
        return None
    return "|".join(re.escape(span) for span in dict.fromkeys(spans))


def glob_match(path: str, pattern: str) -> bool:
    """Match a workspace-relative POSIX path against a guardrail glob.

    ``**`` spans directories, ``*``/``?`` stay within one segment, and a
    pattern without ``/`` matches the basename anywhere (gitignore style).
    """
    pattern = pattern.strip().removeprefix("./")
    if not pattern:
        return False
    if len(pattern) > MAX_GLOB_CHARS:
        raise LivingKnowledgeError(f"Glob exceeds {MAX_GLOB_CHARS} characters.")
    target = path if "/" in pattern else PurePosixPath(path).name
    if "*" not in pattern and "?" not in pattern:
        return target == pattern

    # Reachable offsets after each token. Every offset is visited at most once
    # per token, regardless of how many wildcard paths reach it.
    offsets = {0}
    end = len(target)
    for token in re.findall(r"\*\*/|\*\*|.", pattern, re.DOTALL):
        if not offsets:
            return False
        if token == "**/":
            offsets.update(i + 1 for i in range(min(offsets), end) if target[i] == "/")
        elif token == "**":
            offsets = set(range(min(offsets), end + 1))
        elif token == "*":
            for i in range(min(offsets), end):
                if i in offsets and target[i] != "/":
                    offsets.add(i + 1)
        elif token == "?":
            offsets = {i + 1 for i in offsets if i < end and target[i] != "/"}
        else:
            offsets = {i + 1 for i in offsets if i < end and target[i] == token}
    return end in offsets


def _validate_globs(globs: list[str], field: str) -> list[str]:
    _check_glob_lengths(globs, field)
    for glob in globs:
        if glob.startswith("/") or re.match(r"^[A-Za-z]:", glob) or ".." in PurePosixPath(glob).parts:
            raise ValueError(f"{field} entry must be workspace-relative without '..': {_redact(glob)!r}")
    return globs


def _derive_scope_globs(root: Path, scope: list[str], anchors: list[Anchor]) -> list[str]:
    globs: list[str] = []
    for item in scope:
        text = item.strip().removeprefix("./")
        if not text:
            continue
        if any(ch in text for ch in "*?"):
            globs.append(text)
            continue
        candidate = (root / text).resolve()
        if not is_safe_path(root, candidate):
            continue
        if text.endswith("/") or candidate.is_dir():
            globs.append(text.rstrip("/") + "/**")
        elif candidate.is_file():
            globs.append(text)
        # Module or symbol names are not paths and do not narrow the scan scope.
    if not globs:
        for anchor in anchors:
            parent = PurePosixPath(anchor["file"]).parent.as_posix()
            globs.append("**" if parent in {"", "."} else f"{parent}/**")
    return sorted(dict.fromkeys(globs)) or ["**"]


def _pattern_risk(nodes: Any, repeated: bool = False, *, lint_flags: int | None = None) -> str | None:
    """Include advisory checks only when diagnostics supply the effective regex flags."""
    ignore_case = bool(lint_flags and lint_flags & re.IGNORECASE)
    previous_repeat = None
    for op, args in nodes:
        name = str(op)
        if name.startswith("GROUPREF"):
            return "backreference"
        if name in {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}:
            minimum, maximum, body = args
            if minimum > 10_000 or (maximum != regex_parser.MAXREPEAT and maximum > 10_000):
                return "excessive repetition bound"
            if repeated and maximum > 1:
                return "potentially expensive repeated group"
            if repeated and lint_flags is not None and minimum < maximum:
                return "potentially expensive repeated group with optional repetition"
            # Identical repeated atoms and wildcards can consume the same text.
            # Different classes such as digits followed by whitespace are common.
            if previous_repeat and maximum > minimum and (
                previous_repeat == body.data or str(previous_repeat[0][0]) == "ANY"
                or (body.data and str(body.data[0][0]) == "ANY")
            ):
                return "potentially expensive adjacent repetitions"
            if issue := _pattern_risk(body, repeated or maximum > 1, lint_flags=lint_flags):
                return issue
            previous_repeat = body.data if maximum > minimum else None
            continue
        previous_repeat = None
        if name == "IN" and repeated and ignore_case:
            # Python folds single-character alternatives such as (a|A) into IN.
            literals = {chr(code) for kind, code in args if str(kind) == "LITERAL"}
            if len({char.casefold() for char in literals}) < len(literals):
                return "overlapping case-insensitive alternatives in repeated group"
        elif name == "BRANCH":
            if repeated:
                initials = {chr(branch[0][1]) for branch in args[1]
                            if branch and str(branch[0][0]) == "LITERAL"}
                if ignore_case:
                    initials = {char.casefold() for char in initials}
                if len(initials) != len(args[1]):
                    return "potentially expensive repeated group with alternatives"
            for branch in args[1]:
                if issue := _pattern_risk(branch, repeated, lint_flags=lint_flags):
                    return issue
        elif name in {"SUBPATTERN", "ASSERT", "ASSERT_NOT", "ATOMIC_GROUP"}:
            flags = lint_flags
            if name == "SUBPATTERN" and flags is not None:
                flags = (flags | args[1]) & ~args[2]
            body = args if name == "ATOMIC_GROUP" else args[-1]
            if issue := _pattern_risk(body, repeated, lint_flags=flags):
                return issue
    return None


def _compile_forbidden(pattern: str, case_sensitive: bool) -> re.Pattern[str]:
    if len(pattern) > MAX_PATTERN_CHARS:
        raise ValueError(f"Invalid forbidden_regex: exceeds {MAX_PATTERN_CHARS} characters.")
    try:
        return re.compile(pattern, 0 if case_sensitive else re.IGNORECASE)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(_redact(f"Invalid forbidden_regex: {exc}")) from None


def _executable_pattern(pattern: str, case_sensitive: bool) -> timed_regex.Pattern:
    """Keep Python syntax validation, then use a timeout even for patterns that pass lint."""
    compiled = _compile_forbidden(pattern, case_sensitive)
    if issue := _pattern_risk(regex_parser.parse(pattern, compiled.flags)):
        raise ValueError(f"Unsafe forbidden_regex: {issue}.")
    try:
        flags = timed_regex.VERSION0 if case_sensitive else timed_regex.VERSION0 | timed_regex.IGNORECASE
        return timed_regex.compile(pattern, flags | timed_regex.MULTILINE)
    except (timed_regex.error, OverflowError, RecursionError) as exc:
        raise ValueError(_redact(f"Invalid forbidden_regex: {exc}")) from None


def _derived_calls(record: Mapping[str, Any]) -> list[str]:
    """Recognize quoted call expressions and historical call prefixes like `round(`."""
    calls = []
    for span in _forbidden_spans(record["prevention_rule"], record["symptom"]):
        match = re.fullmatch(r"([\w.]+)\s*\((?:[^()]*\))?", span)
        if not match or not all(part.isidentifier() for part in match[1].split(".")):
            return []
        calls.append(match[1])
    return list(dict.fromkeys(calls))


def _ci_snippet(guardrail_id: str, matcher: str | None, globs: list[str], excludes: list[str]) -> str:
    lines = [
        f"# RepoBrain guardrail {guardrail_id} (exit code 1 on violation)",
        "rb check-guardrails --workspace . --require-rules" + (" --run-commands" if matcher == "command" else ""),
        f"# matcher: {matcher}",
        "# scope_glob: " + ", ".join(globs),
    ]
    if excludes:
        lines.append("# exclude_glob: " + ", ".join(excludes))
    return "\n".join(lines)


def _validate_calls(calls: object) -> list[str]:
    if not isinstance(calls, list) or any(
        not isinstance(name, str) or not all(part.isidentifier() for part in name.split(".")) for name in calls
    ):
        raise ValueError("forbidden_calls must be a list of dotted Python names.")
    return calls


def _call_prefix(regex: str) -> list[str]:
    """Recognize a whole call-prefix pattern used by pre-AST pitfall reports."""
    if regex.startswith(r"\b") and regex.endswith(r"\s*\("):
        name = regex.removeprefix(r"\b").removesuffix(r"\s*\(")
        if name.isidentifier():
            return [name]
    return []


def _build_guardrail(
    root: Path,
    record: Mapping[str, Any],
    *,
    forbidden_regex: str | None,
    forbidden_calls: list[str] | None = None,
    scope_glob: list[str] | None,
    exclude_glob: list[str] | None,
    case_sensitive: bool,
    message: str | None,
    source: str,
) -> Guardrail | None:
    regex = forbidden_regex
    calls = forbidden_calls or []
    if not regex and not calls:
        regex = derive_forbidden_regex(record["prevention_rule"], record["symptom"])
        calls = _derived_calls(record)
    elif regex and not calls and case_sensitive:
        calls = _call_prefix(regex)
    globs = _validate_globs(
        scope_glob or _derive_scope_globs(root, record["scope"], record["anchors"]), "scope_glob"
    )
    excludes = _validate_globs(list(exclude_glob or []), "exclude_glob")
    for glob in globs + excludes:
        _reject_secret(glob, "guardrail glob")
    if regex is not None:
        _reject_secret(regex, "forbidden_regex")
        _compile_forbidden(regex, case_sensitive)
    elif not calls:
        return None
    matcher = "ast_call" if calls else "regex"
    guardrail_id = _guardrail_id(record["id"])
    return {
        "id": guardrail_id,
        "pitfall_id": record["id"],
        "title": record["title"],
        "matcher": matcher,
        "forbidden_calls": calls,
        "command": None,
        "match_comments": False,
        "forbidden_regex": regex,
        "scope_glob": globs,
        "exclude_glob": excludes,
        "case_sensitive": bool(case_sensitive),
        "message": _redact(message.strip()) if message and message.strip()
        else f"{record['title']}: {record['prevention_rule']}",
        "ci_check_snippet": _ci_snippet(guardrail_id, matcher, globs, excludes),
        "source": source,
    }


# ---------------------------------------------------------------------------
# Persisted record validation
# ---------------------------------------------------------------------------


def _validate_stored_anchor(root: Path | None, raw: object, where: str) -> Anchor:
    if not isinstance(raw, dict):
        raise LivingKnowledgeError(f"{where}: anchor must be an object.")
    file_value = raw.get("file")
    try:
        if root is None:
            # Index paths are lexical. A working-tree symlink must never
            # redirect an anchor or change whether a staged rule applies.
            path = PurePosixPath(_require_text(file_value, "Anchor file"))
            if path.is_absolute() or ".." in path.parts or not path.parts or "\x00" in file_value:
                raise ValueError("Invalid staged anchor path.")
            relative = path.as_posix()
        else:
            _, relative = _resolve_inside(root, file_value, what="Anchor")
        line = _int_line(raw.get("line"), "line")
        end_line = _int_line(raw.get("end_line"), "end_line")
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: {exc}") from None
    if end_line is not None and (line is None or end_line < line):
        raise LivingKnowledgeError(f"{where}: invalid anchor line range for {relative}.")
    digest = raw.get("sha256")
    if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
        raise LivingKnowledgeError(f"{where}: anchor {relative} has no valid sha256.")
    if "declaration" in raw:
        try:
            if PurePosixPath(relative).suffix.lower() not in PYTHON_SUFFIXES or not line or not end_line:
                raise ValueError("Invalid Python declaration location.")
            validate_declaration(raw["declaration"], raw.get("symbol"))
        except ValueError as exc:
            raise LivingKnowledgeError(f"{where}: {exc}") from None
    return {
        "file": relative,
        "line": line,
        "end_line": end_line,
        "quote": str(raw.get("quote") or ""),
        "symbol": str(raw.get("symbol") or ""),
        "sha256": digest,
        **({"declaration": raw["declaration"]} if "declaration" in raw else {}),
    }


def _validate_stored_guardrail(raw: object, where: str, *, report_unsupported: bool = False) -> Guardrail:
    if not isinstance(raw, dict):
        raise LivingKnowledgeError(f"{where}: guardrail must be an object.")
    _validate_text_encoding(raw, where)
    if "schema_version" in raw:
        _check_version(raw["schema_version"], where)
    try:
        guardrail_id = _validate_id(raw.get("id"), "guardrail id")  # type: ignore[arg-type]
        pitfall_id = raw.get("pitfall_id")
        if pitfall_id is not None:
            _validate_id(pitfall_id, "guardrail pitfall_id")
        matcher = raw.get("matcher")
        if isinstance(matcher, dict):
            config = matcher
            matcher = config.get("type")
            if not matcher:
                raise ValueError("matcher.type is required.")
        else:
            config = raw
        regex = config.get("pattern", config.get("forbidden_regex", raw.get("forbidden_regex")))
        if regex is not None and not isinstance(regex, str):
            raise ValueError("forbidden_regex must be a string or null.")
        regex = regex or None
        calls = _validate_calls(config.get("forbidden_calls", raw.get("forbidden_calls", [])))
        if (matcher is None and not calls and regex and pitfall_id and raw.get("source") == "explicit"
                and raw.get("case_sensitive", True) and not raw.get("match_comments")):
            calls = _call_prefix(regex)
        command = config.get("command", raw.get("command"))
        if command is not None:
            args = [command] if isinstance(command, str) else command
            if (
                not isinstance(args, list) or not args
                or not all(isinstance(arg, str) and "\x00" not in arg for arg in args)
                or not args[0].strip()
            ):
                raise ValueError("command must be a shell string or a non-empty argument list.")
            for arg in args:
                _reject_secret(arg, "command")
        if matcher is None:
            if calls:
                matcher = "ast_call"
            elif command:
                matcher = "command"
            elif regex:
                matcher = "regex"
        supported = matcher in (None, "ast_call", "command", "regex")
        if not supported and not (report_unsupported and isinstance(matcher, str)):
            raise ValueError("matcher must be ast_call, command or regex.")
        if supported and (matcher == "ast_call") != bool(calls):
            raise ValueError("ast_call requires non-empty forbidden_calls.")
        if supported and ((matcher == "command") != bool(command) or (command and regex)):
            raise ValueError("command matcher requires a command and no other matcher.")
        if matcher == "regex" and not regex:
            raise ValueError("regex matcher requires forbidden_regex or pattern.")
        match_comments = config.get("match_comments", raw.get("match_comments", False))
        if not isinstance(match_comments, bool):
            raise ValueError("match_comments must be a boolean.")  # noqa: TRY004 - invalid record data
        case_sensitive = config.get("case_sensitive", raw.get("case_sensitive", True))
        if not isinstance(case_sensitive, bool):
            raise ValueError("case_sensitive must be a boolean.")  # noqa: TRY004 - invalid record data
        if regex is not None:
            _compile_forbidden(regex, case_sensitive)
        globs = _validate_globs(_str_list(raw.get("scope_glob"), "scope_glob") or ["**"], "scope_glob")
        excludes = _validate_globs(_str_list(raw.get("exclude_glob"), "exclude_glob"), "exclude_glob")
        source = raw.get("source", "manual")
        if not isinstance(source, str) or source not in GUARDRAIL_SOURCES:
            raise ValueError(f"source must be one of {sorted(GUARDRAIL_SOURCES)}.")
        title = _optional_text(raw.get("title"), "title")
        message = _optional_text(raw.get("message"), "message")
        snippet = raw.get("ci_check_snippet")
        if snippet is not None and not isinstance(snippet, str):
            raise ValueError("ci_check_snippet must be a string.")
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: invalid guardrail: {exc}") from None
    return {
        "id": guardrail_id,
        "pitfall_id": pitfall_id,
        "title": title or guardrail_id,
        "matcher": matcher,
        "forbidden_calls": calls,
        "command": command,
        "match_comments": match_comments,
        "forbidden_regex": regex,
        "scope_glob": globs,
        "exclude_glob": excludes,
        "case_sensitive": case_sensitive,
        "message": message or title or guardrail_id,
        "ci_check_snippet": snippet or _ci_snippet(guardrail_id, matcher, globs, excludes),
        "source": source,
    }


def _timestamp(value: str) -> datetime:
    moment = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value)
    if moment.tzinfo is None:
        raise ValueError("Expected a timezone-aware timestamp.")
    return moment.astimezone(timezone.utc)


def _updated_stamp(record: Mapping[str, Any], moment: datetime) -> str:
    fields = ("created_at", "updated_at", "last_seen_at")
    return _iso(max(moment, *(_timestamp(record[key]) for key in fields if key in record)))


def _validate_common(root: Path | None, raw: dict, where: str, statuses: frozenset[str]) -> dict[str, Any]:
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


def _validate_pitfall(root: Path | None, raw: object, where: str) -> PitfallRecord:
    if not isinstance(raw, dict):
        raise LivingKnowledgeError(f"{where}: record must be a JSON object.")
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
    guardrail_raw = raw.get("guardrail")
    guardrail = None if guardrail_raw is None else _validate_stored_guardrail(guardrail_raw, where)
    # Old releases graduated prose with a null matcher. Normalize on read so
    # neither the checker nor consumers of verified records claim coverage.
    if guardrail and not guardrail["matcher"]:
        guardrail = None
    if common["status"] == "graduated_to_guardrail" and not guardrail:
        common["status"] = "advisory_reminder"
    return {
        "schema_version": SCHEMA_VERSION,
        "recurrence_count": common["recurrence_count"],
        "id": common["id"],
        "title": common["title"],
        "symptom": symptom,
        "root_cause": root_cause,
        "prevention_rule": prevention_rule,
        "scope": common["scope"],
        "anchors": common["anchors"],
        "terms": terms,
        "last_seen_at": last_seen,
        "expires_at": common["expires_at"],
        "status": common["status"],
        "guardrail": guardrail,
        "created_at": common["created_at"],
        "updated_at": common["updated_at"],
    }


def _validate_decision(root: Path, raw: object, where: str) -> DecisionRecord:
    if not isinstance(raw, dict):
        raise LivingKnowledgeError(f"{where}: record must be a JSON object.")
    common = _validate_common(root, raw, where, DECISION_STATUSES)
    try:
        decision = _require_text(raw.get("decision"), "decision")
        rationale = _optional_text(raw.get("rationale"), "rationale")
        invariants = _str_list(raw.get("invariants"), "invariants")
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: {exc}") from None
    return {
        "schema_version": SCHEMA_VERSION,
        "recurrence_count": common["recurrence_count"],
        "id": common["id"],
        "title": common["title"],
        "decision": decision,
        "rationale": rationale,
        "invariants": invariants,
        "scope": common["scope"],
        "anchors": common["anchors"],
        "expires_at": common["expires_at"],
        "status": common["status"],
        "created_at": common["created_at"],
        "updated_at": common["updated_at"],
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
    # Original JSONL writers did not include a version. The guardrail envelope did.
    default = None if store.path.name == GUARDRAILS_FILENAME else 1
    version = payload.get("schema_version", default)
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


def _repair_legacy_guardrail_id(rule: object) -> bool:
    """Upgrade only the exact overlong ID produced by earlier pitfall writers."""
    if not isinstance(rule, dict) or rule.get("source") not in ("explicit", "derived"):
        return False
    pid = rule.get("pitfall_id")
    if not isinstance(pid, str) or not _ID_RE.fullmatch(pid):
        return False
    old = f"guardrail-{pid}"
    if len(old) <= _MAX_ID_LENGTH or rule.get("id") != old:
        return False
    rule["id"] = _guardrail_id(pid)
    snippet = rule.get("ci_check_snippet")
    if isinstance(snippet, str):
        rule["ci_check_snippet"] = snippet.replace(old, rule["id"], 1)
    return True


def _read_store(
    root: Path, filename: str, *, diagnose: bool = False, staged: bool = False, report_unsupported: bool = False,
    proposed: str | None = None,
) -> _Store:
    """Validate disk or proposed content. Only disk reads can repair legacy IDs."""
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
    if filename == GUARDRAILS_FILENAME:
        try:
            store.content = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            issue(exc, data.count(b"\n", 0, exc.start) + 1)
            return store
        try:
            payload = json.loads(store.content, parse_constant=_invalid_constant)
            if not isinstance(payload, dict):
                raise LivingKnowledgeError(f"{store.path}: expected a JSON object.")
            version = _schema(store, payload, str(store.path))
            items = payload.get("guardrails")
            if not isinstance(items, list):
                raise LivingKnowledgeError(f"{store.path}: 'guardrails' must be a list.")
            _validate_text_encoding({k: v for k, v in payload.items() if k != "guardrails"}, str(store.path))
            if version < SCHEMA_VERSION:
                store.upgrades[1] = {**payload, "schema_version": SCHEMA_VERSION}
        except (ValueError, RecursionError) as exc:
            issue(exc, getattr(exc, "lineno", None))
            return store
        for index, item in enumerate(items):
            if store.errors_truncated:
                break
            where = f"{store.path}#guardrails[{index}]"
            try:
                if proposed is None and _repair_legacy_guardrail_id(item):
                    store.upgrades[1] = {**payload, "schema_version": SCHEMA_VERSION}
                add(_validate_stored_guardrail(item, where, report_unsupported=report_unsupported), where)
            except (ValueError, OverflowError, RecursionError) as exc:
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
            repaired = False
            if filename == PITFALLS_FILENAME:
                rule = payload.get("guardrail")
                if proposed is None and isinstance(rule, dict) and rule.get("pitfall_id") == payload.get("id"):
                    repaired = _repair_legacy_guardrail_id(rule)
                record = _validate_pitfall(None if staged else root, payload, where)
            else:
                record = _validate_decision(root, payload, where)
            add(record, where)
            if version < SCHEMA_VERSION or repaired:
                upgraded = {**payload, "schema_version": SCHEMA_VERSION,
                            "recurrence_count": record["recurrence_count"]}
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
        stores = [_read_store(root, name) for name in
                  (PITFALLS_FILENAME, DECISIONS_FILENAME, GUARDRAILS_FILENAME)]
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
            "lines": list(store.upgrades) if store.path.name != GUARDRAILS_FILENAME else [],
            "envelope": store.path.name == GUARDRAILS_FILENAME,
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


def _checked_content(content: str, name: str) -> str:
    try:
        size = len(content.encode("utf-8"))
    except UnicodeEncodeError:
        raise LivingKnowledgeError(f"{name}: invalid Unicode surrogate.") from None
    if size > MAX_STORE_BYTES:
        raise LivingKnowledgeError(f"{name} exceeds MAX_STORE_BYTES={MAX_STORE_BYTES}")
    if "\x00" in content:
        raise LivingKnowledgeError(f"{name} contains a NUL byte")
    return content


def _migration_content(store: _Store) -> str:
    if store.path.name == GUARDRAILS_FILENAME:
        content = json.dumps(store.upgrades[1], ensure_ascii=False, indent=2) + "\n"
    else:
        lines = store.content.split("\n")
        for lineno, record in store.upgrades.items():
            lines[lineno - 1] = json.dumps(record, ensure_ascii=False, sort_keys=True)
        content = "\n".join(lines)
    return _checked_content(content, store.path.name)


def _save_records(root: Path, store: _Store, *, dry_run: bool = False) -> None:
    """Validate related guardrails before replacing either file under the writer lock."""
    guardrails = _read_store(root, GUARDRAILS_FILENAME) if store.path.name == PITFALLS_FILENAME else None
    content = _checked_content(
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in store.records),
        store.path.name,
    )
    if guardrails:
        _read_store(root, PITFALLS_FILENAME, proposed=content)
        ordered = _merged_guardrails(store.records, guardrails.records)
        envelope = _checked_content(json.dumps(
            {"schema_version": SCHEMA_VERSION, "guardrails": ordered}, ensure_ascii=False, indent=2,
        ) + "\n", GUARDRAILS_FILENAME)
        _read_store(root, GUARDRAILS_FILENAME, proposed=envelope)
    affected = [store, guardrails] if guardrails else [store]
    if dry_run:
        if any(item.upgrades for item in affected):
            _safe_control_path(root, "backups", directory=True)
        return
    _check_cancellation(committing=True)
    _backup_legacy(root, affected)
    atomic_write_text(_safe_control_path(root, store.path.name), content, newline="")
    if guardrails:
        atomic_write_text(_safe_control_path(root, GUARDRAILS_FILENAME), envelope, newline="")


# ---------------------------------------------------------------------------
# Freshness verification
# ---------------------------------------------------------------------------


def _check_anchor(
    root: Path, anchor: dict[str, Any], index: StagedFiles | None, sources: dict[str, AnchorSource],
) -> DriftDetail | None:
    relative = str(anchor["file"])
    expected = str(anchor["sha256"])
    try:
        if relative not in sources:
            if index is not None:
                data = index.read(relative)
            else:
                candidate = (root / relative).resolve()
                if not candidate.is_relative_to(root):
                    raise LivingKnowledgeError(f"Anchor path escapes the workspace: {relative!r}")
                if not candidate.is_file():
                    return {
                        "file": relative,
                        "reason": "missing",
                        "expected_sha256": expected,
                        "actual_sha256": None,
                        "detail": f"anchor missing: {relative} was deleted or moved",
                    }
                data = candidate.read_bytes()
            sources[relative] = AnchorSource(data)
        source = sources[relative]
        actual = source.sha256
    except OSError as exc:
        return {
            "file": relative,
            "reason": "unreadable",
            "expected_sha256": expected,
            "actual_sha256": None,
            "detail": f"anchor unreadable: {relative} ({exc.__class__.__name__}: {exc})",
        }
    if actual == expected:
        if "declaration" in anchor:
            try:
                source.locate_unchanged(anchor)
            except ValueError as exc:
                raise LivingKnowledgeError(f"Anchor {relative}: {exc}") from exc
        return None
    detail = f"anchor changed: {relative} (sha256 {expected[:12]} -> {actual[:12]})"
    quote, symbol = anchor.get("quote") or "", anchor.get("symbol") or ""
    if "declaration" in anchor:
        relocated = dict(anchor)
        reason = source.check_symbol(relocated)
        if reason is None and quote:
            region = _region(
                source.data.decode("utf-8", errors="replace"),
                relocated["line"], relocated["end_line"],
            )
            if _squash(quote) not in _squash(region):
                reason = "quoted evidence no longer present in declaration"
        if reason is None:
            anchor.update(relocated)
            return None
        detail += f"; {reason}"
    if quote or symbol:
        region = _region(
            source.data.decode("utf-8", errors="replace"),
            anchor.get("line"),
            anchor.get("end_line"),
        )
        missing = [
            label
            for label, present in (
                ("quote", not quote or _squash(quote) in _squash(region)),
                ("symbol", not symbol or symbol in region),
            )
            if not present
        ]
        if missing:
            detail += f"; anchored {' and '.join(missing)} no longer present"
    return {
        "file": relative,
        "reason": "changed",
        "expected_sha256": expected,
        "actual_sha256": actual,
        "detail": detail,
    }


def _confidence(view: Mapping[str, Any], now: datetime, half_life_days: float) -> dict[str, Any]:
    """A first report starts at 0.65, a second at 0.85. Drift retains 40% of evidence."""
    if (isinstance(half_life_days, bool) or not isinstance(half_life_days, (int, float))
            or not math.isfinite(half_life_days) or half_life_days <= 0):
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
    eligible = False
    if "decision" in view:
        reason = "decision"
    elif not view["is_fresh"]:
        reason = view["status"]
    elif (view.get("guardrail") or {}).get("source") == "explicit":
        eligible, reason = True, "explicit guardrail"
    elif count < GUARDRAIL_RECURRENCE_THRESHOLD:
        reason = "insufficient recurrence"
    elif confidence < PROMOTION_CONFIDENCE:
        reason = "low confidence"
    elif view["base_status"] == "advisory_reminder" and not view.get("guardrail"):
        reason = "no executable matcher"
    else:
        eligible, reason = True, "recurrence and confidence thresholds met"
    return {
        "confidence": confidence,
        "decay_factor": round(decay, 6),
        "promotion_eligible": eligible,
        "promotion_reason": reason,
    }


def verify_record_freshness(
    workspace: Path | str,
    record: Mapping[str, Any],
    *,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    now: datetime | None = None,
    index: StagedFiles | None = None,
    _sources: dict[str, AnchorSource] | None = None,
) -> dict[str, Any]:
    """Return a verified copy of a pitfall/decision record.

    Added keys: ``base_status`` (persisted status), ``status`` (effective
    status, see module docstring for precedence), ``is_expired``,
    ``is_drifted``, ``is_fresh``, ``was_graduated``, ``drift`` (list of
    :class:`DriftDetail`) and ``drift_reasons`` (human-readable strings).
    """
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
        if index and anchor["file"] not in index.paths:
            continue
        if issue := _check_anchor(root, anchor, index, sources):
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
            "was_graduated": base_status == "graduated_to_guardrail",
            "drift": drift,
            "drift_reasons": reasons,
        }
    )
    view.update(_confidence(view, moment, half_life_days))
    return view


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_pitfalls(
    workspace: Path | str, *, now: datetime | None = None, verify: bool = True,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> list[dict[str, Any]]:
    """Load ``.repobrain/pitfalls.jsonl`` in file order.

    ``verify=True`` returns :func:`verify_record_freshness` views with an extra
    ``source`` key; ``verify=False`` returns validated stored records.

    Raises:
        LivingKnowledgeError: Malformed line, schema violation, duplicate id or
            anchor path escaping the workspace.
    """
    root = _workspace_root(workspace)
    records = _read_store(root, PITFALLS_FILENAME).records
    if not verify:
        return [dict(r) for r in records]
    sources: dict[str, AnchorSource] = {}
    return [
        {
            **verify_record_freshness(root, r, now=now, half_life_days=half_life_days, _sources=sources),
            "source": f".repobrain/{PITFALLS_FILENAME}",
        }
        for r in records
    ]


def load_decisions(
    workspace: Path | str, *, now: datetime | None = None, verify: bool = True,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> list[dict[str, Any]]:
    """Load ``.repobrain/decisions.jsonl`` (same contract as :func:`load_pitfalls`)."""
    root = _workspace_root(workspace)
    records = _read_store(root, DECISIONS_FILENAME).records
    if not verify:
        return [dict(r) for r in records]
    sources: dict[str, AnchorSource] = {}
    return [
        {
            **verify_record_freshness(root, r, now=now, half_life_days=half_life_days, _sources=sources),
            "source": f".repobrain/{DECISIONS_FILENAME}",
        }
        for r in records
    ]


def load_guardrails(workspace: Path | str) -> list[Guardrail]:
    """Load a validated guardrail envelope from schema 1 or 2."""
    return _read_store(_workspace_root(workspace), GUARDRAILS_FILENAME).records


def _merged_guardrails(pitfalls: Sequence[PitfallRecord], existing: Sequence[Guardrail]) -> list[Guardrail]:
    """Build guardrails.json from graduated pitfalls, keeping manual entries."""
    pitfall_ids = {p["id"] for p in pitfalls}
    merged: dict[str, Guardrail] = {
        g["id"]: g
        for g in existing
        if not g.get("pitfall_id") or g["pitfall_id"] not in pitfall_ids
    }
    for pitfall in pitfalls:
        rule = pitfall["guardrail"]
        if pitfall["status"] == "graduated_to_guardrail" and rule:
            if rule["id"] in merged:
                raise LivingKnowledgeError(_redact(f"Conflicting guardrail id {rule['id']!r} in {GUARDRAILS_FILENAME}."))
            merged[rule["id"]] = rule
    return [merged[key] for key in sorted(merged)]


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


# ---------------------------------------------------------------------------
# Health diagnostics
# ---------------------------------------------------------------------------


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


def _regex_warning(guardrail: Guardrail) -> str | None:
    """Conservative lint only. Never run a user pattern against sample input."""
    pattern = guardrail["forbidden_regex"]
    if not pattern:
        return None if guardrail["matcher"] else "missing forbidden_regex or other executable matcher"
    compiled = _compile_forbidden(pattern, guardrail["case_sensitive"])
    parsed = regex_parser.parse(pattern, compiled.flags)
    if issue := _pattern_risk(parsed, lint_flags=compiled.flags):
        return issue
    if parsed.getwidth()[0] == 0:
        return "matches empty string"
    return None


def diagnose_living_knowledge(
    workspace: Path | str, *, now: datetime | None = None,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> dict[str, Any]:
    """Inspect stores without taking a write lock, changing files or exposing record bodies."""
    root = _workspace_root(workspace)

    def snapshot():
        stores = [_read_store(root, name, diagnose=True) for name in
                  (PITFALLS_FILENAME, DECISIONS_FILENAME, GUARDRAILS_FILENAME)]
        files, legacy = {}, {}
        for name, loader in ((RULES_FILENAME, load_rules_md),
                             (LEGACY_DECISIONS_RELPATH, load_legacy_decisions_md)):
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
    pitfalls, decisions, guardrails = stores
    clock_skew = []
    freshness = {"active": 0, "needs_review": 0, "expired": 0, "graduated": 0}
    advisories = _advisory_warnings(pitfalls.records)
    anchor_counts = {"current": 0, "changed": 0, "missing": 0, "unreadable": 0}
    anchor_issues = []
    low_confidence, decayed = [], []
    sources: dict[str, AnchorSource] = {}
    for store in (pitfalls, decisions):
        for record in store.records:
            try:
                record["anchors"] = _production_anchors(record["anchors"])
                view = verify_record_freshness(root, record, now=moment, half_life_days=half_life_days, _sources=sources)
            except (OSError, LivingKnowledgeError, RuntimeError) as exc:
                store.error(f"{record['id']}: {exc}")
                continue
            anchor_counts["current"] += len(record["anchors"]) - len(view["drift"])
            for drift in view["drift"]:
                anchor_counts[drift["reason"]] += 1
                anchor_issues.append({
                    "kind": "pitfall" if store is pitfalls else "decision",
                    "id": _redact(record["id"]), **_redact_output(drift),
                })
            future = [key for key in ("created_at", "updated_at", "last_seen_at")
                      if key in record and _timestamp(record[key]) > moment]
            if future:
                clock_skew.append({"file": store.path.name, "id": _redact(record["id"]), "fields": future})
            status = view["status"]
            key = "graduated" if status == "graduated_to_guardrail" else status
            freshness[key] = freshness.get(key, 0) + 1
            summary = {"file": store.path.name, "id": _redact(record["id"]),
                       "confidence": view["confidence"], "decay_factor": view["decay_factor"]}
            if view["confidence"] < LOW_CONFIDENCE:
                low_confidence.append(summary)
            if view["decay_factor"] <= 0.5:
                decayed.append(summary)

    duplicates = []
    truncated = math.comb(len(pitfalls.records), 2) > MAX_DUPLICATE_PAIRS
    for left, right in islice(combinations(pitfalls.records, 2), MAX_DUPLICATE_PAIRS):
        score, reason = _similarity(left, right)
        if score >= SIMILARITY_THRESHOLD:
            duplicates.append({"ids": [_redact(left["id"]), _redact(right["id"])],
                               "match_score": score, "match_reason": reason})

    specs, sync_issues = _guardrail_specs({p["id"]: p for p in pitfalls.records}, guardrails.records)
    for issue in sync_issues:
        guardrails.error(issue)
    regex_checks = [{"id": _redact(spec["id"]), "warning": _regex_warning(spec)}
                    for spec in specs.values()]

    for store in stores:
        files[store.path.name] = {
            "present": store.present, "schema_versions": sorted(store.versions),
            "migration_needed": bool(store.upgrades), "valid_records": len(store.records),
            "errors": store.errors, "errors_truncated": store.errors_truncated,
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
    warning = (advisories or freshness["expired"] or freshness["needs_review"] or anchor_issues
               or migration_needed or truncated or clock_skew or low_confidence or decayed or duplicates
               or any(item["warning"] for item in regex_checks)
               or alignment["legacy_only"] or alignment["structured_only"]
               or (alignment["rules_present"] and not files[RULES_FILENAME]["nonempty"]))
    return {
        "status": "error" if errors else "warning" if warning else "ok",
        "store_present": any(info["present"] for info in files.values()),
        "schema_version": SCHEMA_VERSION, "migration_needed": migration_needed,
        "anchor_counts": anchor_counts, "anchor_issues": anchor_issues,
        "files": files, "freshness": freshness, "low_confidence": low_confidence,
        "decayed": decayed, "near_duplicates": duplicates,
        "duplicate_checks_truncated": truncated, "clock_skew": clock_skew,
        "guardrail_regex_checks": regex_checks, "advisory_warnings": advisories, "legacy": alignment,
    }


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def _find_pitfall_match(
    existing: Sequence[PitfallRecord], candidate: Mapping[str, Any], explicit_id: str | None
) -> tuple[int, str, float, str] | None:
    scored = []
    for index, pitfall in enumerate(existing):
        if explicit_id is not None:
            if explicit_id == pitfall["id"]:
                return index, "id", 1.0, "explicit id"
            continue
        if candidate["id"] == pitfall["id"] and _affinity(candidate, pitfall):
            return index, "id", 1.0, "generated id and compatible source"
        score, reason = _similarity(candidate, pitfall)
        if score >= SIMILARITY_THRESHOLD:
            scored.append((-score, pitfall["id"], index, reason))
    if not scored:
        return None
    negative_score, _, index, reason = min(scored)
    return index, "similarity", -negative_score, reason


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
    forbidden_regex: str | None = None,
    forbidden_calls: Sequence[str] | None = None,
    scope_glob: Sequence[str] | str | None = None,
    exclude_glob: Sequence[str] | str | None = None,
    case_sensitive: bool = True,
    guardrail_message: str | None = None,
    dry_run: bool = False,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record a pitfall occurrence, merging recurrences and escalating at 2 hits.

    Matching order: ``pitfall_id`` (or the deterministic derived id) exact
    match, then the most similar pitfall with overlapping scope/anchor files
    whose bilingual similarity is ``>= SIMILARITY_THRESHOLD``.

    On a match: ``recurrence_count += 1``; scope/terms/anchors are merged
    (changed sources require rebaselining); empty text fields are filled;
    ``expires_at`` is replaced when given.  At ``recurrence_count >= 2`` the
    pitfall graduates if fresh, sufficiently confident and executable.
    Otherwise recurring prose becomes an advisory reminder. An explicit
    matcher graduates immediately if fresh. ``guardrails.json`` is re-synced.

    Returns:
        The verified pitfall view (see :func:`verify_record_freshness`) plus
        ``recording = {"action": "created"|"merged", "match": "id"|"similarity"|None,
        "similarity": float|None, "escalated": bool}``. The top-level match_score
        and match_reason explain the evidence used. Dry runs share all validation.

    Raises:
        ValueError / FileNotFoundError: invalid input or anchors.
        LivingKnowledgeError: existing store is malformed.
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
    explicit_globs = _str_list(scope_glob, "scope_glob") or None
    explicit_excludes = _str_list(exclude_glob, "exclude_glob")
    explicit_regex = (forbidden_regex or "").strip() or None
    _validate_text_encoding(guardrail_message, "guardrail_message")
    _validate_text_encoding(explicit_regex, "forbidden_regex")
    explicit_calls = _validate_calls(_str_list(forbidden_calls, "forbidden_calls"))
    for name in explicit_calls:
        _reject_secret(name, "forbidden_calls")
    explicit_guardrail = bool(explicit_regex or explicit_calls or explicit_globs or explicit_excludes)
    if explicit_regex is not None:
        _reject_secret(explicit_regex, "forbidden_regex")
        _compile_forbidden(explicit_regex, case_sensitive)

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
                "guardrail": None,
                "created_at": stamp,
                "updated_at": stamp,
            }
            pitfalls.append(record)  # type: ignore[arg-type]
            previous_status = None
            match_kind, similarity, reason = None, None, "no compatible match"
        else:
            index, match_kind, similarity, reason = match
            record = dict(pitfalls[index])
            previous_status = record["status"]
            record["recurrence_count"] += 1
            record["last_seen_at"] = _updated_stamp(record, moment)
            record["scope"] = list(dict.fromkeys([*record["scope"], *scope_list]))
            record["terms"] = list(dict.fromkeys([*record["terms"], *terms_list]))
            record["anchors"] = _merge_anchors(record["anchors"], built_anchors)
            if not record["root_cause"]:
                record["root_cause"] = cause_text
            if (
                derive_forbidden_regex(record["prevention_rule"], record["symptom"]) is None
                and derive_forbidden_regex(rule_text, symptom_text) is not None
            ):
                if derive_forbidden_regex(rule_text) is not None:
                    record["prevention_rule"] = rule_text
                else:
                    record["symptom"] = symptom_text
            if expiry is not None:
                record["expires_at"] = expiry
            record["updated_at"] = record["last_seen_at"]
            pitfalls[index] = record  # type: ignore[assignment]

        proposed = record.get("guardrail")
        if explicit_guardrail:
            proposed = _build_guardrail(
                root,
                record,
                forbidden_regex=explicit_regex,
                forbidden_calls=explicit_calls,
                scope_glob=explicit_globs,
                exclude_glob=explicit_excludes,
                case_sensitive=case_sensitive,
                message=guardrail_message,
                source="explicit",
            ) or proposed
        if record["recurrence_count"] >= GUARDRAIL_RECURRENCE_THRESHOLD and (
            not proposed or proposed["source"] == "derived"
        ):
            proposed = _build_guardrail(
                root,
                record,
                forbidden_regex=None,
                scope_glob=None,
                exclude_glob=None,
                case_sensitive=case_sensitive,
                message=guardrail_message,
                source="derived",
            )
            if not proposed and record["status"] == "active":
                record["status"] = "advisory_reminder"

        view = verify_record_freshness(
            root, {**record, "guardrail": proposed}, now=moment, half_life_days=half_life_days,
        )
        if view["promotion_eligible"] and proposed:
            record["guardrail"] = proposed
            record["status"] = "graduated_to_guardrail"
            view.update(status=record["status"], base_status=record["status"], was_graduated=True)
        view["warnings"] = _advisory_warnings([record])
        view["guardrail"] = record["guardrail"]
        _save_records(root, store, dry_run=dry_run)

        view["dry_run"] = dry_run
        view["source"] = f".repobrain/{PITFALLS_FILENAME}"
        view.update(match_score=similarity or 0.0, match_reason=reason)
        view["recording"] = {
            "action": "created" if match is None else "merged",
            "match": match_kind,
            "similarity": similarity if match_kind == "similarity" else None,
            "escalated": record["status"] == "graduated_to_guardrail"
            and previous_status != "graduated_to_guardrail",
        }
        return _redact_output(view)

    return _record_operation(root, dry_run, record_occurrence)


def _legacy_log_content(root: Path, moment: datetime, record_id: str, decision: str, rationale: str) -> str:
    """Mirror a decision into ``decisions/log.md`` using ``rb log-decision``'s format."""
    existing = _control_text(root, LEGACY_DECISIONS_RELPATH)
    stamp = moment.strftime("%Y-%m-%d %H:%M:%S UTC")
    block = (f"\n## {stamp}\n<!-- repobrain:decision:{record_id} -->\n\n"
             f"**Decision:** {decision}\n\n**Rationale:** {rationale}\n")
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
    title_text = _redact(
        _optional_text(title, "title") or decision_text.splitlines()[0].strip()[:80]
    )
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
            decisions.append(record)  # type: ignore[arg-type]
        else:
            record = dict(decisions[index])
            record["recurrence_count"] += 1
            record.update(
                {"title": title_text, "decision": decision_text, "rationale": rationale_text}
            )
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
            decisions[index] = record  # type: ignore[assignment]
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


def _refresh_anchors(root: Path, record: dict, moment: datetime) -> None:
    record["anchors"] = _build_anchors(root, record["anchors"])
    if record["status"] == "needs_review":
        record["status"] = "graduated_to_guardrail" if record.get("guardrail") else "active"
    record["updated_at"] = _updated_stamp(record, moment)
    if "last_seen_at" in record:
        record["last_seen_at"] = record["updated_at"]


def rebaseline_stale_anchors(
    workspace: Path | str, *, record_id: str | None = None, all_stale: bool = False,
    kind: RecordKind | None = None, dry_run: bool = False, now: datetime | None = None,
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
            store = _read_store(root, filename)
            before = len(changes)
            for record in store.records:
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
                _save_records(root, store, dry_run=True)
                affected.append(store)
        if record_id is not None and not found:
            raise ValueError(f"Unknown record id {record_id!r}.")
        if not dry_run:
            for store in affected:
                _save_records(root, store)
        return {"dry_run": dry_run, "changes": _redact_output(changes),
                "updated": 0 if dry_run else len(changes)}

    return _record_operation(root, dry_run, plan_and_apply)


def rebaseline_anchors(
    workspace: Path | str,
    record_id: str,
    *,
    kind: RecordKind,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Accept the current source after human review: recompute anchor SHA-256s.

    Every anchor is re-validated (file must exist, quote/symbol must still be
    present); a base status of ``needs_review`` returns to ``active`` (or
    ``graduated_to_guardrail`` when the pitfall has a guardrail).

    Raises:
        KeyError: Unknown record id.
        FileNotFoundError / ValueError: An anchor can no longer be satisfied;
            re-record the item with new anchors instead.
    """
    if kind not in ("pitfall", "decision"):
        raise ValueError(f"kind must be 'pitfall' or 'decision', got {kind!r}.")
    root = _workspace_root(workspace)
    moment = _utc_now(now)
    filename = PITFALLS_FILENAME if kind == "pitfall" else DECISIONS_FILENAME
    with _store_lock(root):
        store = _read_store(root, filename)
        records = store.records
        index = next((i for i, r in enumerate(records) if r["id"] == record_id), None)
        if index is None:
            raise KeyError(f"No {kind} with id {record_id!r} in .repobrain/{filename}.")
        record = records[index]
        _refresh_anchors(root, record, moment)
        _save_records(root, store)
    view = verify_record_freshness(root, record, now=moment)
    view["source"] = f".repobrain/{filename}"
    return _redact_output(view)


# ---------------------------------------------------------------------------
# Guardrail checking
# ---------------------------------------------------------------------------


def _iter_scan_files(
    root: Path, target_paths: Sequence[str | Path] | None, *, onerror: Callable[[OSError], None],
) -> list[tuple[str, Path]]:
    starts: list[tuple[Path, str]] = []
    if target_paths is None:
        starts.append((root, ""))
    else:
        for raw in target_paths:
            resolved, relative = (
                (root, "") if str(raw) in {".", "./"} else _resolve_inside(root, raw, what="Target")
            )
            if not resolved.exists():
                raise FileNotFoundError(f"Guardrail target does not exist: {raw}")
            starts.append((resolved, relative))
    found: dict[str, Path] = {}
    for start, relative in starts:
        if relative and any(should_skip_dir(part) for part in PurePosixPath(relative).parts[:-1]):
            continue
        if start.is_file():
            if not start.is_symlink():
                found[relative] = start
            continue
        if relative and should_skip_dir(start.name):
            continue
        for dirpath, dirnames, filenames in os.walk(start, followlinks=False, onerror=onerror):
            dirnames[:] = sorted(d for d in dirnames if not should_skip_dir(d))
            for name in filenames:
                path = Path(dirpath) / name
                if path.is_symlink() or not path.is_file():
                    continue
                found[path.relative_to(root).as_posix()] = path
    return sorted(found.items())


def _advisory_warnings(records: Sequence[Mapping[str, Any]]) -> list[str]:
    return [
        _redact(f"pitfall {p['id']}: advisory_reminder has no guardrail spec and no automated enforcement. "
                "Supply --forbidden-regex or quote a forbidden call.")
        for p in records if p["status"] == "advisory_reminder"
    ]


def _guardrail_core(guardrail: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        guardrail.get("pitfall_id"),
        guardrail.get("matcher"),
        guardrail.get("forbidden_calls"),
        guardrail.get("command"),
        guardrail.get("match_comments"),
        guardrail.get("forbidden_regex"),
        tuple(guardrail.get("scope_glob") or ()),
        tuple(guardrail.get("exclude_glob") or ()),
        guardrail.get("case_sensitive", True),
    )


def _guardrail_specs(pitfalls: dict[str, dict], guardrails: list[Guardrail]) -> tuple[dict[str, Guardrail], list[str]]:
    """Resolve authoritative specs and report broken links in both directions."""
    warnings: list[str] = []
    specs: dict[str, Guardrail] = {}
    for pitfall in pitfalls.values():
        if pitfall["status"] != "graduated_to_guardrail":
            if pitfall["status"] == "active" and pitfall.get("guardrail"):
                warnings.append(f"pitfall {pitfall['id']} has a guardrail but is not graduated.")
            continue
        if pitfall.get("guardrail") is None:
            warnings.append(f"pitfall {pitfall['id']} is graduated_to_guardrail but has no guardrail spec.")
            continue
        spec = pitfall["guardrail"]
        if spec["pitfall_id"] != pitfall["id"] or spec["id"] in specs:
            warnings.append(f"guardrail {spec['id']}: inconsistent source pitfall {pitfall['id']}.")
        specs[spec["id"]] = spec
    missing = set(specs) - {g["id"] for g in guardrails}
    for key in sorted(missing):
        warnings.append(f"guardrail {key}: missing from guardrails.json.")
    for guardrail in guardrails:
        source = pitfalls.get(guardrail.get("pitfall_id") or "")
        if source is None and guardrail.get("pitfall_id"):
            warnings.append(f"guardrail {guardrail['id']}: source pitfall {guardrail['pitfall_id']} "
                            f"not found in {PITFALLS_FILENAME}.")
        if guardrail["id"] in specs:
            if _guardrail_core(guardrail) != _guardrail_core(specs[guardrail["id"]]):
                warnings.append(
                    f"guardrail {guardrail['id']}: guardrails.json is out of sync with pitfalls.jsonl; "
                    "using pitfalls.jsonl."
                )
            continue
        if source is not None and source["status"] == "advisory_reminder" and not guardrail["matcher"]:
            continue  # Older stores mirrored the same advisory in both files.
        if source is not None and source["status"] != "graduated_to_guardrail":
            warnings.append(
                f"guardrail {guardrail['id']}: source pitfall {source['id']} is not graduated "
                f"(base status {source['status']}); not enforced."
            )
            continue
        if source is not None:
            warnings.append(f"guardrail {guardrail['id']}: out of sync with pitfall {source['id']}.")
        specs[guardrail["id"]] = guardrail

    return specs, warnings


def _run_guardrail_command(root: Path, guardrail: Guardrail) -> int:
    command = guardrail["command"]
    assert command
    try:
        result = subprocess.run(
            command, shell=isinstance(command, str), cwd=root, timeout=60, check=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LivingKnowledgeError(_redact(f"guardrail {guardrail['id']}: command failed: {exc}")) from exc
    return result.returncode


def _matching_lines(
    source: Source, rule: Guardrail, pattern: timed_regex.Pattern | None,
) -> dict[int, str]:
    """One finding per rule/line, with the backend that located it, also used by replay."""
    if rule["matcher"] == "ast_call":
        lines = {}
        for symbol in rule["forbidden_calls"]:
            for hit in source.match_call_universal(symbol):
                lines.setdefault(hit["line"], hit["actual_backend"])
        return lines
    assert pattern is not None
    text = source.text if rule["match_comments"] else source.code
    try:
        hits = match_regex(text, source.path, pattern, strip_trivia=False, timeout=REGEX_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        raise LivingKnowledgeError(_redact(
            f"guardrail {rule['id']}: forbidden_regex timed out at {source.path}"
        )) from exc
    return {hit["line"]: hit["actual_backend"] for hit in hits if hit["line"] <= len(source.lines)}


@dataclass
class _RuleScan:
    rule: Guardrail
    configured: str
    pattern: timed_regex.Pattern | None = None
    backends: set[str] = field(default_factory=set)
    evaluated: int = 0
    skips: list[str] = field(default_factory=list)
    status: CoverageStatus = "covered"

    def applies(self, relative: str) -> bool:
        return any(glob_match(relative, g) for g in self.rule["scope_glob"]) and not any(
            glob_match(relative, g) for g in self.rule["exclude_glob"]
        )

    def evaluate(self, source: Source) -> dict[int, str]:
        matches = _matching_lines(source, self.rule, self.pattern)
        self.evaluated += 1
        if self.rule["matcher"] == "ast_call":
            self.backends.add("universal_lexer")
            if source.suffix in PYTHON_SUFFIXES:
                self.backends.add("python_ast")
        else:
            self.backends.add("regex")
        return matches

    def coverage(self) -> RuleCoverageRecord:
        return RuleCoverageRecord(
            rule_id=self.rule["id"], configured_matcher=self.configured,
            actual_backends_used=self.backends, applicable_files_count=self.evaluated + len(self.skips),
            evaluated_files_count=self.evaluated, skipped_files_count=len(self.skips),
            skip_reasons=self.skips, status=self.status,
        )


def check_guardrails(
    workspace: Path | str,
    target_paths: Sequence[str | Path] | None = None,
    include_drifted: bool = True,
    *,
    now: datetime | None = None,
    staged: bool = False,
    require_rules: bool = False,
    run_commands: bool = False,
) -> GuardrailCheckResult:
    """Scan the workspace for guardrail violations (CI gate).

    Guardrails come from graduated pitfalls in ``pitfalls.jsonl`` (authoritative)
    plus manual entries in ``guardrails.json``.  Guardrails whose source pitfall
    is expired are not enforced. Drifted ones are enforced only when
    ``include_drifted`` is true. Staged checks read Git index blobs exclusively.
    Commands require an explicit opt-in and a working-tree check.
    With ``require_rules``, every active file rule must evaluate its full
    scope and at least one file. Coverage gaps never report PASS.  Skips ``SKIP_DIRS`` (``.git``,
    ``.repobrain``, ``node_modules``, ``__pycache__``, ...), symlinks, binary
    files (NUL byte) and files above ``MAX_SCAN_BYTES`` (with a warning).

    Raises:
        LivingKnowledgeError: A stored regex/glob is invalid.
        ValueError / FileNotFoundError: A target path is outside the workspace
            or missing.
    """
    root = _workspace_root(workspace)
    records, guardrails = _read_snapshot(
        root, lambda: (
            _read_store(root, PITFALLS_FILENAME, staged=staged).records,
            _read_store(root, GUARDRAILS_FILENAME, report_unsupported=require_rules).records,
        )
    )
    raw = {p["id"]: p for p in records}
    specs, warnings = _guardrail_specs(raw, guardrails)
    warnings.extend(_advisory_warnings(records))
    index = StagedFiles(root, target_paths) if staged and specs else None
    active: list[_RuleScan] = []
    unsupported: list[_RuleScan] = []
    coverage: list[RuleCoverageRecord] = []
    commands: list[Guardrail] = []
    sources: dict[str, AnchorSource] = {}
    for guardrail_id in sorted(specs):
        guardrail = specs[guardrail_id]
        record = raw.get(guardrail.get("pitfall_id") or "")
        source = verify_record_freshness(root, record, now=now, index=index, _sources=sources) if record else None
        if source is not None and source["is_expired"]:
            warnings.append(
                f"guardrail {guardrail_id}: source pitfall {source['id']} expired "
                f"(expires_at={source.get('expires_at')}); not enforced."
            )
            continue
        if source is not None and source["is_drifted"]:
            reasons = "; ".join(source["drift_reasons"])
            if not include_drifted:
                warnings.append(
                    f"guardrail {guardrail_id}: source pitfall {source['id']} needs review ({reasons}); "
                    "skipped because include_drifted=False."
                )
                continue
            warnings.append(
                f"guardrail {guardrail_id}: source pitfall {source['id']} needs review ({reasons}); "
                "still enforced."
            )
        configured = guardrail["matcher"] or "none"
        if configured == "command":
            if not run_commands:
                reason = "command skipped. Use --run-commands in a trusted workspace."
                warnings.append(f"guardrail {guardrail_id}: {reason}")
                coverage.append(RuleCoverageRecord(
                    guardrail_id, configured, status="unsupported_matcher", skip_reasons=[reason],
                ))
                continue
            if staged:
                raise ValueError("--run-commands cannot run workspace commands against a staged snapshot.")
            commands.append(guardrail)
            continue
        if configured not in ("ast_call", "regex"):
            reason = (f"unsupported matcher {configured}." if guardrail["matcher"]
                      else "no forbidden_regex or other executable matcher.")
            warnings.append(f"guardrail {guardrail_id}: {reason}")
            unsupported.append(_RuleScan(guardrail, configured, status="unsupported_matcher"))
            continue
        regex = guardrail["forbidden_regex"]
        # A pre-AST derived rule still contains its source text. Upgrade only
        # an exact generated pattern, leaving user-authored regexes intact.
        if record and guardrail["source"] == "derived" and guardrail["matcher"] == "regex":
            calls = _derived_calls(record)
            if calls and regex == derive_forbidden_regex(record["prevention_rule"], record["symptom"]):
                guardrail = {**guardrail, "matcher": "ast_call", "forbidden_calls": calls}
        try:
            pattern = _executable_pattern(regex, guardrail["case_sensitive"]) if regex else None
        except ValueError as exc:
            raise LivingKnowledgeError(_redact(f"guardrail {guardrail_id}: {exc}")) from None
        active.append(_RuleScan(guardrail, configured, pattern))

    violations: list[GuardrailViolation] = []

    def report(rule: Guardrail, file: str, line: int, snippet: str, backend: str) -> None:
        pitfall = raw.get(rule["pitfall_id"] or "")
        violations.append({
            "guardrail_id": rule["id"],
            "pitfall_id": rule["pitfall_id"],
            "title": rule["title"],
            "matcher": rule["matcher"],
            "actual_backend": backend,
            "file": file,
            "line": line,
            "snippet": redact_secrets(snippet.strip())[:240],
            "forbidden_regex": rule["forbidden_regex"],
            "prevention_rule": pitfall["prevention_rule"] if pitfall else "",
            "message": rule["message"],
        })

    def evaluation_error(scans: Sequence[_RuleScan], context: str, exc: Exception) -> None:
        reason = _redact(f"{context}: {exc}")
        if not require_rules:
            raise LivingKnowledgeError(reason) from exc
        warnings.append(reason)
        for scan in scans:
            scan.status = "evaluation_error"
            scan.skips.append(reason)

    def walk_error(exc: OSError) -> None:
        # Until the directory is enumerated, any file rule could match a descendant.
        evaluation_error(active, "Cannot enumerate directory", exc)

    checked_files = 0
    if active or unsupported:
        paths = sorted(index.paths) if index else [
            name for name, _ in _iter_scan_files(root, target_paths, onerror=walk_error)
        ]
        for relative in paths:
            for scan in unsupported:
                if scan.applies(relative):
                    scan.skips.append(f"{relative}: unsupported matcher {scan.configured}")
            applicable = [scan for scan in active if scan.applies(relative)]
            if not applicable:
                continue
            try:
                size = index.size(relative) if index else (root / relative).stat().st_size
                if size > MAX_SCAN_BYTES:
                    reason = f"skipped {relative}: {size} bytes exceeds MAX_SCAN_BYTES={MAX_SCAN_BYTES}."
                    warnings.append(reason)
                    for scan in applicable:
                        scan.skips.append(reason)
                    continue
                data = index.read(relative, limit=MAX_SCAN_BYTES) if index else (root / relative).read_bytes()
                if b"\x00" in data:
                    reason = f"skipped {relative}: binary file."
                    warnings.append(reason)
                    # Relaxed workspace scans historically target text files only.
                    if require_rules:
                        for scan in applicable:
                            scan.skips.append(reason)
                    continue
                source_file = Source(relative, data)
            except (SyntaxError, OSError, ValueError) as exc:
                evaluation_error(applicable, f"Cannot analyze {relative}", exc)
                continue
            evaluated = False
            for scan in applicable:
                try:
                    matches = scan.evaluate(source_file)
                except (SyntaxError, tokenize.TokenError, RecursionError, UnicodeError, LivingKnowledgeError) as exc:
                    evaluation_error([scan], f"Cannot analyze {relative}", exc)
                    continue
                evaluated = True
                for lineno, backend in matches.items():
                    report(scan.rule, relative, lineno, source_file.lines[lineno - 1], backend)
            checked_files += int(evaluated)

    coverage.extend(scan.coverage() for scan in [*active, *unsupported])
    for rule in commands:
        try:
            code = _run_guardrail_command(root, rule)
        except LivingKnowledgeError as exc:
            if not require_rules:
                raise
            coverage.append(RuleCoverageRecord(
                rule["id"], "command", status="evaluation_error", skip_reasons=[str(exc)],
            ))
            warnings.append(str(exc))
            continue
        if code:
            report(rule, ".repobrain/guardrails.json", 0, f"Command exited with status {code}", "command")
        coverage.append(RuleCoverageRecord(rule["id"], "command", ["command"]))

    violations.sort(key=lambda v: (v["file"], v["line"], v["guardrail_id"]))
    coverage.sort(key=lambda record: record.rule_id)
    summary = summarize_coverage(coverage)
    outcome = compute_guardrail_gate_outcome(violations, summary, require_rules, strict_coverage=require_rules)
    status = {"passed": "PASS", "failed": "FAIL"}.get(outcome["status"], outcome["status"])
    return _redact_output({
        **outcome,
        "status": status,
        "checked_guardrails": len(active) + len(commands),
        "checked_files": checked_files,
        "rule_coverage": [asdict(record) for record in coverage],
        "coverage_summary": asdict(summary),
        "violations": violations,
        "warnings": warnings + outcome["warnings"],
    })


# ---------------------------------------------------------------------------
# Query and rendering
# ---------------------------------------------------------------------------


def _literal_in(term: str, text: str) -> bool:
    if not term or term not in text:
        return False
    left = r"\b" if re.match(r"\w", term[0], re.ASCII) else ""
    right = r"\b" if re.match(r"\w", term[-1], re.ASCII) else ""
    return re.search(left + re.escape(term) + right, text, re.ASCII) is not None


def _score_record(
    record: Mapping[str, Any],
    query_cf: str,
    query_tokens: set[str],
    paths: list[str],
    symbols: list[str],
) -> tuple[int, list[str]]:
    score = 0
    reasons: list[str] = []
    keys = _scope_keys(record)
    guardrail = record.get("guardrail") if isinstance(record.get("guardrail"), Mapping) else None
    for path in paths:
        best = 0
        for key in keys:
            if path == key:
                best = max(best, 40)
            elif _keys_overlap(path, key):
                best = max(best, 25)
        if best == 0 and guardrail is not None:
            globs = guardrail.get("scope_glob") or []
            excludes = guardrail.get("exclude_glob") or []
            if any(glob_match(path, g) for g in globs) and not any(
                glob_match(path, x) for x in excludes
            ):
                best = 25
        if best:
            score += best
            reasons.append(f"path:{path}")
    names = {s.casefold() for s in record.get("scope") or []}
    names.update((a.get("symbol") or "").casefold() for a in record.get("anchors") or [])
    names.update(t.casefold() for t in record.get("terms") or [])
    names.discard("")
    seen_symbols: set[str] = set()
    for symbol in symbols:
        symbol_cf = symbol.casefold()
        if symbol_cf in names and symbol_cf not in seen_symbols:
            seen_symbols.add(symbol_cf)
            score += 30
            reasons.append(f"symbol:{symbol}")
    for term in record.get("terms") or []:
        if _literal_in(term.casefold(), query_cf):
            score += 12
            reasons.append(f"term:{term}")
    if query_tokens:
        strong_text = " ".join([record.get("title") or "", *(record.get("terms") or []), *(record.get("scope") or [])])
        weak_text = " ".join(
            [
                str(record.get(field) or "")
                for field in ("symptom", "root_cause", "prevention_rule", "decision", "rationale")
            ]
            + list(record.get("invariants") or [])
        )
        strong = text_features(strong_text) & query_tokens
        weak = (text_features(weak_text) & query_tokens) - strong
        if strong or weak:
            score += 3 * len(strong) + len(weak)
            reasons.append("text:" + ",".join(sorted(strong | weak)[:8]))
    return score, reasons


def _tier(record: Mapping[str, Any]) -> int:
    if record["status"] == "expired":
        return 3
    if record["status"] == "needs_review":
        return 2
    return 0 if record["status"] == "graduated_to_guardrail" else 1


def _stale_warning(kind: str, record: Mapping[str, Any]) -> str | None:
    if record["is_expired"]:
        return (
            f"[EXPIRED] {kind} {record['id']} '{record['title']}' expired "
            f"(expires_at={record.get('expires_at')}); do not treat it as current."
        )
    if record["is_drifted"]:
        return (
            f"[NEEDS_REVIEW] {kind} {record['id']} '{record['title']}': "
            f"{'; '.join(record['drift_reasons'])}; re-verify against the source before relying on it."
        )
    return None


def has_authorized_guardrail(pitfall: Mapping[str, Any]) -> bool:
    """Whether someone wrote the pitfall's guardrail, rather than recurrence deriving it."""
    guardrail = pitfall.get("guardrail")
    return bool(pitfall["was_graduated"] and guardrail and guardrail["source"] != "derived")


def select_recurring_pitfalls(ranked: Sequence[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Keep authorized rules, stale rule status and up to ``limit`` fresh recurring pitfalls."""
    selected: list[dict[str, Any]] = []
    remaining = max(0, limit)
    for pitfall in ranked:
        if has_authorized_guardrail(pitfall) or (pitfall["was_graduated"] and not pitfall["is_fresh"]):
            selected.append(pitfall)
        elif (
            remaining and pitfall["is_fresh"]
            and pitfall["recurrence_count"] >= GUARDRAIL_RECURRENCE_THRESHOLD
        ):
            selected.append(pitfall)
            remaining -= 1
    return selected


def query_living_knowledge(
    workspace: Path | str,
    query: str = "",
    *,
    paths: Sequence[str] | None = None,
    symbols: Sequence[str] | None = None,
    max_pitfalls: int = 5,
    max_decisions: int = 5,
    include_rules: bool = True,
    max_rules_chars: int = DEFAULT_MAX_RULES_CHARS,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    now: datetime | None = None,
    recurring_only: bool = False,
    rule_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Retrieve the highest-priority living knowledge for a task.

    Matching uses scope/anchor path prefixes (``paths``), exact names
    (``symbols`` against scope, anchor symbols and terms), literal terms in the
    query and bilingual token overlap.  With no query, paths or symbols every
    record matches.  Ordering: fresh graduated guardrails, fresh active items,
    ``needs_review``, ``expired``; then score; then id.  Every matched stale
    item yields a warning even when it falls outside the ``max_*`` limits.
    With ``recurring_only``, stale and one-off lessons are left out before the limit is
    applied, and pitfalls with an authorized guardrail (see
    :func:`has_authorized_guardrail`) neither need to recur nor count towards it.
    When supplied, ``rule_paths`` restricts guardrails to concrete file hints
    (excluding synthetic dotted module names used for relevance scoring).
    Oversized wildcard paths are ignored with a warning. Malformed stores
    raise ``LivingKnowledgeError`` with the offending file and line.

    Returns:
        ``{"query", "paths", "symbols", "rules": {"path", "content",
        "truncated"} | None, "pitfalls": [...], "decisions": [...],
        "guardrails": [...], "warnings": [...], "counts": {...}}``.  Pitfalls and
        decisions are verified views with ``score`` and ``match_reasons``;
        legacy ``decisions/log.md`` entries carry ``legacy=True``.
    """
    root = _workspace_root(workspace)
    moment = _utc_now(now)
    warnings: list[str] = []
    unique_paths: dict[str, None] = {}
    for index, raw in enumerate(paths or []):
        text = str(raw).strip()
        if len(text) > MAX_GLOB_CHARS and ("*" in text or "?" in text):
            warnings.append(f"Ignored paths[{index}]: glob exceeds {MAX_GLOB_CHARS} characters.")
            continue
        try:
            _, relative = _resolve_inside(root, raw, what="Query")
        except ValueError:
            relative = text.removeprefix("./").rstrip("/")  # Non-path module names.
        if relative:
            unique_paths[relative] = None
    path_list = list(unique_paths)
    symbol_list = _str_list(list(symbols or []), "symbols", case_insensitive=True)
    query_text = (query or "").strip()
    query_cf = query_text.casefold()
    query_tokens = text_features(query_cf)
    # Ignoring an invalid filter must not turn a scoped request into a full listing.
    match_all = not (query_text or path_list or symbol_list or warnings)

    def snapshot():
        return (load_pitfalls(root, verify=False), load_decisions(root, verify=False),
                load_legacy_decisions_md(root), load_guardrails(root),
                load_rules_md(root) if include_rules else None)

    pitfalls, decisions, legacy, stored_guardrails, loaded = _read_snapshot(root, snapshot)
    _, legacy_only = _aligned_decisions(decisions, legacy)
    sources: dict[str, AnchorSource] = {}
    for records, filename in ((pitfalls, PITFALLS_FILENAME), (decisions, DECISIONS_FILENAME)):
        for index, record in enumerate(records):
            view = verify_record_freshness(root, record, now=moment, half_life_days=half_life_days, _sources=sources)
            records[index] = {**view, "source": f".repobrain/{filename}"}
    for entry in legacy_only:
        view = verify_record_freshness(root, entry, now=moment, half_life_days=half_life_days)
        view["source"] = f".repobrain/{LEGACY_DECISIONS_RELPATH}"
        decisions.append(view)

    min_score = 1 if len(query_tokens) == 1 and not path_list and not symbol_list else MIN_QUERY_SCORE

    def applicable(rule: Mapping[str, Any]) -> bool:
        return not rule_paths or any(
            any(glob_match(path, g) for g in rule["scope_glob"])
            and not any(glob_match(path, g) for g in rule["exclude_glob"])
            for path in rule_paths
        )

    def _rank(kind: str, records: list[dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], int]:
        matched = []
        for record in records:
            if record.get("guardrail") and not applicable(record["guardrail"]):
                continue
            if match_all:
                score, reasons = 1, ["all"]
            else:
                score, reasons = _score_record(record, query_cf, query_tokens, path_list, symbol_list)
                if score < min_score:
                    continue
            matched.append({**record, "score": score, "match_reasons": reasons})
        if recurring_only and kind == "pitfall":
            matched.sort(key=lambda r: (_tier(r), -r["score"], -r["confidence"], r["id"]))
        else:
            matched.sort(key=lambda r: (_tier(r), -r["score"], r["id"]))
        for record in matched:
            warning = _stale_warning(kind, record)
            if warning:
                warnings.append(warning)
        if kind == "pitfall" and recurring_only:
            return select_recurring_pitfalls(matched, limit), len(matched)
        return matched[: max(0, limit)], len(matched)

    top_pitfalls, pitfall_count = _rank("pitfall", pitfalls, max_pitfalls)
    top_decisions, decision_count = _rank("decision", decisions, max_decisions)

    guardrails: list[dict[str, Any]] = []
    seen_guardrails: set[str] = set()
    for pitfall in top_pitfalls:
        if pitfall["was_graduated"] and pitfall.get("guardrail"):
            guardrails.append(
                {**pitfall["guardrail"], "pitfall_status": pitfall["status"], "is_fresh": pitfall["is_fresh"]}
            )
            seen_guardrails.add(pitfall["guardrail"]["id"])
    pitfall_ids = {p["id"] for p in pitfalls}
    for guardrail in stored_guardrails:
        if not guardrail["matcher"] or guardrail["id"] in seen_guardrails or guardrail.get("pitfall_id") in pitfall_ids:
            continue
        if not applicable(guardrail):
            continue
        matched_guardrail = match_all
        if not matched_guardrail and path_list:
            matched_guardrail = any(
                glob_match(path, g) and not any(glob_match(path, x) for x in guardrail["exclude_glob"])
                for path in path_list
                for g in guardrail["scope_glob"]
            )
        if not matched_guardrail and query_tokens:
            g_strong = (
                text_features(
                    f"{guardrail.get('title') or ''} {guardrail.get('forbidden_regex') or ''}"
                )
                & query_tokens
            )
            g_weak = (text_features(str(guardrail.get("message") or "")) & query_tokens) - g_strong
            matched_guardrail = (3 * len(g_strong) + len(g_weak) >= min_score) or (
                bool(guardrail.get("forbidden_regex"))
                and _literal_in(str(guardrail["forbidden_regex"]).casefold(), query_cf)
            )
        if matched_guardrail:
            guardrails.append({**guardrail, "pitfall_status": None, "is_fresh": True})
            seen_guardrails.add(guardrail["id"])

    rules = None
    if loaded is not None:
        content = loaded["content"]
        truncated = len(content) > max_rules_chars
        rules = {
            "path": loaded["path"],
            "content": content[:max_rules_chars] if truncated else content,
            "truncated": truncated,
        }

    return _redact_output({
        "query": query_text,
        "paths": path_list,
        "symbols": symbol_list,
        "rules": rules,
        "pitfalls": top_pitfalls,
        "decisions": top_decisions,
        "guardrails": guardrails,
        "warnings": warnings,
        "counts": {
            "pitfalls_matched": pitfall_count,
            "decisions_matched": decision_count,
            "pitfalls_returned": len(top_pitfalls),
            "decisions_returned": len(top_decisions),
        },
    })


def _status_tag(record: Mapping[str, Any], default: str) -> str:
    if record["is_expired"]:
        return "[EXPIRED]"
    if record["is_drifted"]:
        return "[NEEDS_REVIEW - SOURCE DRIFTED]"
    return "[GUARDRAIL]" if record.get("was_graduated") else default


def render_living_knowledge_markdown(result: Mapping[str, Any]) -> str:
    """Render a :func:`query_living_knowledge` result for prompt injection.

    Items are tagged ``[GUARDRAIL]``, ``[PITFALL]``, ``[DECISION]``,
    ``[NEEDS_REVIEW - SOURCE DRIFTED]`` or ``[EXPIRED]``.  Returns ``""`` when
    there is nothing to render.
    """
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
        guardrail = item.get("guardrail")
        if item.get("was_graduated") and guardrail and guardrail.get("forbidden_regex"):
            pitfall_lines.append(
                f"  - Forbidden pattern: `{guardrail['forbidden_regex']}` in "
                f"{', '.join(guardrail['scope_glob'])}"
            )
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

    standalone = [g for g in result.get("guardrails") or [] if g.get("pitfall_status") is None]
    if standalone:
        sections.append(
            "### Hard Guardrails\n\n"
            + "\n".join(
                f"- [GUARDRAIL] **{g['title']}** (`{g['id']}`): {g['message']}"
                + (f" Forbidden pattern: `{g['forbidden_regex']}`." if g.get("forbidden_regex") else "")
                for g in standalone
            )
        )

    if result.get("warnings"):
        sections.append("### Freshness Warnings\n\n" + "\n".join(f"- {w}" for w in result["warnings"]))
    if not sections:
        return ""
    return "## RepoBrain Living Knowledge\n\n" + "\n\n".join(sections) + "\n"


def format_living_knowledge_for_ask(
    workspace: Path | str,
    query: str = "",
    *,
    paths: Sequence[str] | None = None,
    symbols: Sequence[str] | None = None,
    max_pitfalls: int = 5,
    max_decisions: int = 5,
    include_rules: bool = True,
    max_rules_chars: int = DEFAULT_MAX_RULES_CHARS,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
    now: datetime | None = None,
) -> str:
    """Query living knowledge and render it as Markdown ready for ``rb-ask``."""
    return render_living_knowledge_markdown(
        query_living_knowledge(
            workspace,
            query,
            paths=paths,
            symbols=symbols,
            max_pitfalls=max_pitfalls,
            max_decisions=max_decisions,
            include_rules=include_rules,
            max_rules_chars=max_rules_chars,
            half_life_days=half_life_days,
            now=now,
        )
    )
