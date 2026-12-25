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
    Deterministic list of hard guardrail rules.  A pitfall that recurs
    (``recurrence_count >= 2``) or that is recorded with an explicit guardrail
    spec *graduates* and its guardrail is synchronised into this file.
``.repobrain/rules.md`` / ``.repobrain/decisions/log.md``
    Human-authored rules and the legacy ``rb log-decision`` log, read for
    backward compatibility.

Freshness contract
------------------
Every anchor stores the SHA-256 of its source file at record time (CRLF is
normalised to LF before hashing so Windows ``autocrlf`` checkouts do not
report false drift).  Each verified read recomputes those hashes and checks
``expires_at``.  The persisted ``status`` is the *base* status; verified
views expose the *effective* status in ``status`` with this precedence:

1. ``expired``       -- ``expires_at`` has passed (or the base status is
   ``expired``).  Date-only values (``YYYY-MM-DD``) stay valid through the
   end of that UTC day; datetimes must carry a timezone and expire at that
   instant.
2. ``needs_review``  -- any anchor file changed, was deleted/moved, or the
   base status is ``needs_review``.
3. the base status   -- ``graduated_to_guardrail`` or ``active``.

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
import json
import logging
import os
import re
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Literal, Mapping, Sequence, TypedDict

from pydantic import ValidationError

from ._utils import is_safe_path, redact_secrets, should_skip_dir
from .contracts import EvidenceSpan
from .storage import (
    _release_lease_lock,
    _win_lock_file,
    atomic_write_json,
    atomic_write_text,
    control_root,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
PITFALLS_FILENAME = "pitfalls.jsonl"
DECISIONS_FILENAME = "decisions.jsonl"
GUARDRAILS_FILENAME = "guardrails.json"
RULES_FILENAME = "rules.md"
LEGACY_DECISIONS_RELPATH = "decisions/log.md"
LOCK_FILENAME = "living_knowledge.lock"

PITFALL_STATUSES = frozenset({"active", "needs_review", "expired", "graduated_to_guardrail"})
DECISION_STATUSES = frozenset({"active", "needs_review", "expired"})
GUARDRAIL_SOURCES = frozenset({"explicit", "derived", "manual"})
GUARDRAIL_RECURRENCE_THRESHOLD = 2
SIMILARITY_THRESHOLD = 0.6
MIN_QUERY_SCORE = 2
MAX_SCAN_BYTES = 2_000_000
DEFAULT_MAX_RULES_CHARS = 8000

PitfallStatus = Literal["active", "needs_review", "expired", "graduated_to_guardrail"]
DecisionStatus = Literal["active", "needs_review", "expired"]
RecordKind = Literal["pitfall", "decision"]


class LivingKnowledgeError(ValueError):
    """A persisted living-knowledge store is malformed or inconsistent."""


# ---------------------------------------------------------------------------
# Typed record shapes (documentation for integrators; values are plain dicts)
# ---------------------------------------------------------------------------


class Anchor(TypedDict):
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
    forbidden_regex: str | None
    scope_glob: list[str]
    exclude_glob: list[str]
    case_sensitive: bool
    message: str
    ci_check_snippet: str
    source: str  # "explicit" | "derived" | "manual"


class PitfallRecord(TypedDict):
    id: str
    title: str
    symptom: str
    root_cause: str
    prevention_rule: str
    scope: list[str]
    anchors: list[Anchor]
    terms: list[str]
    recurrence_count: int
    expires_at: str | None
    status: PitfallStatus
    guardrail: Guardrail | None
    created_at: str
    updated_at: str


class DecisionRecord(TypedDict):
    id: str
    title: str
    decision: str
    rationale: str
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
    forbidden_regex: str
    prevention_rule: str
    message: str


class GuardrailCheckResult(TypedDict):
    status: Literal["PASS", "FAIL"]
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


def expiry_cutoff(expires_at: str) -> datetime:
    """Return the first UTC instant at which ``expires_at`` counts as expired.

    ``YYYY-MM-DD`` stays valid through the end of that UTC day, so the cutoff is
    the next day's midnight.  Datetimes must include a timezone (``Z`` or an
    offset) and expire at that instant.

    Raises:
        ValueError: If the value is not a supported ISO-8601 date/datetime.
    """
    text = str(expires_at).strip()
    if _DATE_ONLY_RE.fullmatch(text):
        try:
            day = date.fromisoformat(text)
        except ValueError:
            raise ValueError(f"Invalid expires_at {text!r}: not a real calendar date.") from None
        return datetime.combine(day + timedelta(days=1), time(), tzinfo=timezone.utc)
    raw = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError(
            f"Invalid expires_at {text!r}: expected 'YYYY-MM-DD' or an ISO-8601 "
            "datetime with timezone such as '2026-12-31T00:00:00Z'."
        ) from None
    if moment.tzinfo is None:
        raise ValueError(
            f"Invalid expires_at {text!r}: datetimes must include a timezone ('Z' or '+HH:MM')."
        )
    return moment.astimezone(timezone.utc)


def normalize_expires_at(value: object) -> str | None:
    """Validate and normalise an ``expires_at`` input.

    ``None`` or an empty string mean "never expires".  Date-only inputs are kept
    as ``YYYY-MM-DD``; datetimes are normalised to UTC ISO-8601.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("expires_at datetimes must be timezone-aware.")
        return _iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        raise ValueError(f"expires_at must be a string, date or datetime, not {type(value).__name__}.")
    text = value.strip()
    if not text:
        return None
    cutoff = expiry_cutoff(text)
    return text if _DATE_ONLY_RE.fullmatch(text) else _iso(cutoff)


# ---------------------------------------------------------------------------
# Locking, paths and hashing
# ---------------------------------------------------------------------------


@contextmanager
def _store_lock(root: Path) -> Iterator[None]:
    """Serialise living-knowledge writers with a blocking OS file lock."""
    control = control_root(root)
    control.mkdir(parents=True, exist_ok=True)
    fd = os.open(control / LOCK_FILENAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if os.name == "nt":
            _win_lock_file(fd, exclusive=True, non_blocking=False)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                _release_lease_lock(fd)
            except OSError as exc:  # os.close below releases the lock regardless.
                logger.warning("Failed to release living-knowledge lock explicitly: %s", exc)
    finally:
        os.close(fd)


def _workspace_root(workspace: Path | str) -> Path:
    return Path(workspace).expanduser().resolve()


def _resolve_inside(root: Path, raw: object, *, what: str) -> tuple[Path, str]:
    """Resolve ``raw`` below ``root`` and return ``(absolute, relative_posix)``."""
    text = str(raw if raw is not None else "").strip()
    if not text:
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

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ANCHOR_STRING_RE = re.compile(r"^(?P<file>.+?)(?::(?P<line>\d+)(?:-(?P<end>\d+))?)?$")
_ANCHOR_INPUT_KEYS = frozenset(
    {"file", "path", "line", "start_line", "end_line", "quote", "excerpt", "symbol", "sha256"}
)


def _require_text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string.")
    return value.strip()


def _optional_text(value: object, field: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string.")
    return value.strip()


def _str_list(values: object, field: str) -> list[str]:
    """Normalise ``None | str | Iterable[str]`` to a de-duplicated list."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, Iterable) or isinstance(values, Mapping):
        raise ValueError(f"{field} must be a string or a list of strings.")
    result: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError(f"{field} entries must be strings, got {type(item).__name__}.")
        text = item.strip()
        if text and text not in result:
            result.append(text)
    return result


def _validate_id(value: str, field: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ValueError(
            f"{field} {value!r} is invalid: use 1-128 characters of letters, digits, '.', '_' or '-'."
        )
    return value


def _derive_id(prefix: str, title: str, body: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")[:48].strip("-")
    digest = hashlib.sha256(f"{title}\n{body}".encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}" if slug else f"{prefix}-{digest}"


def _redact(value: str) -> str:
    return redact_secrets(value) if value else value


def _redact_list(values: list[str]) -> list[str]:
    return list(dict.fromkeys(_redact(item) for item in values))


def _int_line(value: object, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"Anchor {field} must be an integer.")
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError(f"Anchor {field} must be an integer, got {value!r}.") from None
    if number < 1:
        raise ValueError(f"Anchor {field} must be >= 1, got {number}.")
    return number


def _build_anchor(root: Path, raw: object) -> Anchor:
    """Validate an anchor input and capture the source file's SHA-256.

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
        raise ValueError(f"Anchor must be a string, mapping or EvidenceSpan, not {type(raw).__name__}.")

    resolved, relative = _resolve_inside(root, data.get("file") or data.get("path"), what="Anchor")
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

    if line is not None or quote or symbol:
        text = resolved.read_text(encoding="utf-8", errors="replace")
        line_count = len(text.splitlines())
        if line is not None and end_line is not None and end_line > line_count:
            raise ValueError(
                f"Anchor {relative}:{line}-{end_line} is outside the file ({line_count} lines)."
            )
        region = _region(text, line, end_line)
        where = f"{relative}:{line}-{end_line}" if line is not None else relative
        if quote and _squash(quote) not in _squash(region):
            raise ValueError(f"Anchor quote not found in {where}: {quote[:80]!r}")
        if symbol and symbol not in region:
            raise ValueError(f"Anchor symbol {symbol!r} not found in {where}.")

    return {
        "file": relative,
        "line": line,
        "end_line": end_line,
        "quote": _redact(quote),
        "symbol": _redact(symbol),
        "sha256": file_sha256(resolved),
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
    return (anchor["file"], anchor.get("line"), anchor.get("end_line"), anchor.get("symbol") or "")


def _merge_anchors(existing: list[Anchor], incoming: list[Anchor]) -> list[Anchor]:
    merged = {_anchor_key(a): a for a in existing}
    for anchor in incoming:  # Re-recorded anchors refresh their SHA-256.
        merged[_anchor_key(anchor)] = anchor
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


def pitfall_similarity(left: Mapping[str, Any], right: Mapping[str, Any]) -> float:
    """Bilingual Dice similarity over title / symptom / prevention_rule."""
    title_s = _dice(text_features(str(left.get("title") or "")), text_features(str(right.get("title") or "")))
    symptom_s = _dice(
        text_features(str(left.get("symptom") or "")), text_features(str(right.get("symptom") or ""))
    )
    rule_s = _dice(
        text_features(str(left.get("prevention_rule") or "")),
        text_features(str(right.get("prevention_rule") or "")),
    )
    combined = _dice(
        text_features(" ".join(str(left.get(f) or "") for f in ("title", "symptom", "prevention_rule"))),
        text_features(" ".join(str(right.get(f) or "") for f in ("title", "symptom", "prevention_rule"))),
    )
    weighted = 0.25 * title_s + 0.45 * symptom_s + 0.30 * rule_s
    return round(max(combined, weighted), 4)


def _scope_keys(record: Mapping[str, Any]) -> set[str]:
    keys = {item.strip().removeprefix("./").rstrip("/") for item in record.get("scope") or []}
    keys.update(anchor["file"] for anchor in record.get("anchors") or [])
    return {key for key in keys if key}


def _keys_overlap(left: str, right: str) -> bool:
    if left == right:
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


def derive_forbidden_regex(prevention_rule: str, symptom: str = "") -> str | None:
    """Derive a deterministic regex from backtick-quoted anti-patterns.

    Backtick spans in ``prevention_rule`` that a clause marks as forbidden
    (``never``/``do not``/``avoid``/``instead of``/``禁止``/``不要``...) win;
    otherwise every backtick span in ``symptom`` is used.  Returns ``None`` when
    no code pattern is quoted -- supply ``forbidden_regex`` explicitly then.
    """
    spans = _negative_code_spans(prevention_rule or "")
    if not spans:
        spans = [s.strip() for s in _BACKTICK_RE.findall(symptom or "") if s.strip()]
    if not spans:
        return None
    return "|".join(re.escape(span) for span in dict.fromkeys(spans))


def _glob_regex(pattern: str) -> re.Pattern[str]:
    out: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            out.append(".*")
            index += 2
        elif pattern[index] == "*":
            out.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append("[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(out) + r"\Z")


def glob_match(path: str, pattern: str) -> bool:
    """Match a workspace-relative POSIX path against a guardrail glob.

    ``**`` spans directories, ``*``/``?`` stay within one segment, and a
    pattern without ``/`` matches the basename anywhere (gitignore style).
    """
    pattern = pattern.strip().removeprefix("./")
    if not pattern:
        return False
    target = path if "/" in pattern else PurePosixPath(path).name
    return _glob_regex(pattern).match(target) is not None


def _validate_globs(globs: list[str], field: str) -> list[str]:
    for glob in globs:
        if glob.startswith("/") or re.match(r"^[A-Za-z]:", glob) or ".." in PurePosixPath(glob).parts:
            raise ValueError(f"{field} entry must be workspace-relative without '..': {glob!r}")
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


def _compile_forbidden(regex: str, case_sensitive: bool) -> re.Pattern[str]:
    try:
        return re.compile(regex, 0 if case_sensitive else re.IGNORECASE)
    except re.error as exc:
        raise ValueError(f"Invalid forbidden_regex {regex!r}: {exc}") from None


def _ci_snippet(guardrail_id: str, regex: str | None, globs: list[str], excludes: list[str]) -> str:
    lines = [
        f"# RepoBrain guardrail {guardrail_id} (exit code 1 on violation)",
        "rb check-guardrails --workspace .",
        f"# forbidden_regex: {regex}" if regex else "# forbidden_regex: <none: add one to enforce>",
        "# scope_glob: " + ", ".join(globs),
    ]
    if excludes:
        lines.append("# exclude_glob: " + ", ".join(excludes))
    return "\n".join(lines)


def _build_guardrail(
    root: Path,
    record: Mapping[str, Any],
    *,
    forbidden_regex: str | None,
    scope_glob: list[str] | None,
    exclude_glob: list[str] | None,
    case_sensitive: bool,
    message: str | None,
    source: str,
) -> Guardrail:
    regex = forbidden_regex or derive_forbidden_regex(record["prevention_rule"], record["symptom"])
    if regex is not None:
        redacted = _redact(regex)
        if redacted != regex:
            raise ValueError("forbidden_regex appears to contain a secret; refusing to persist it.")
        _compile_forbidden(regex, case_sensitive)
    globs = _validate_globs(
        scope_glob or _derive_scope_globs(root, record["scope"], record["anchors"]), "scope_glob"
    )
    excludes = _validate_globs(list(exclude_glob or []), "exclude_glob")
    guardrail_id = f"guardrail-{record['id']}"
    return {
        "id": guardrail_id,
        "pitfall_id": record["id"],
        "title": record["title"],
        "forbidden_regex": regex,
        "scope_glob": globs,
        "exclude_glob": excludes,
        "case_sensitive": bool(case_sensitive),
        "message": _redact(message.strip()) if message and message.strip()
        else f"{record['title']}: {record['prevention_rule']}",
        "ci_check_snippet": _ci_snippet(guardrail_id, regex, globs, excludes),
        "source": source,
    }


# ---------------------------------------------------------------------------
# Persisted record validation
# ---------------------------------------------------------------------------


def _validate_stored_anchor(root: Path, raw: object, where: str) -> Anchor:
    if not isinstance(raw, dict):
        raise LivingKnowledgeError(f"{where}: anchor must be an object.")
    file_value = raw.get("file")
    try:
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
    return {
        "file": relative,
        "line": line,
        "end_line": end_line,
        "quote": str(raw.get("quote") or ""),
        "symbol": str(raw.get("symbol") or ""),
        "sha256": digest,
    }


def _validate_stored_guardrail(raw: object, where: str) -> Guardrail:
    if not isinstance(raw, dict):
        raise LivingKnowledgeError(f"{where}: guardrail must be an object.")
    try:
        guardrail_id = _validate_id(raw.get("id"), "guardrail id")  # type: ignore[arg-type]
        pitfall_id = raw.get("pitfall_id")
        if pitfall_id is not None:
            _validate_id(pitfall_id, "guardrail pitfall_id")
        regex = raw.get("forbidden_regex")
        if regex is not None and not isinstance(regex, str):
            raise ValueError("forbidden_regex must be a string or null.")
        regex = regex or None
        case_sensitive = raw.get("case_sensitive", True)
        if not isinstance(case_sensitive, bool):
            raise ValueError("case_sensitive must be a boolean.")
        if regex is not None:
            _compile_forbidden(regex, case_sensitive)
        globs = _validate_globs(_str_list(raw.get("scope_glob"), "scope_glob") or ["**"], "scope_glob")
        excludes = _validate_globs(_str_list(raw.get("exclude_glob"), "exclude_glob"), "exclude_glob")
        source = raw.get("source", "manual")
        if source not in GUARDRAIL_SOURCES:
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
        "forbidden_regex": regex,
        "scope_glob": globs,
        "exclude_glob": excludes,
        "case_sensitive": case_sensitive,
        "message": message or title or guardrail_id,
        "ci_check_snippet": snippet or _ci_snippet(guardrail_id, regex, globs, excludes),
        "source": source,
    }


def _validate_common(root: Path, raw: dict, where: str, statuses: frozenset[str]) -> dict[str, Any]:
    try:
        record_id = _validate_id(raw.get("id"), "id")  # type: ignore[arg-type]
        title = _require_text(raw.get("title"), "title")
        status = raw.get("status")
        if status not in statuses:
            raise ValueError(f"status must be one of {sorted(statuses)}, got {status!r}.")
        created_at = _require_text(raw.get("created_at"), "created_at")
        updated_at = _require_text(raw.get("updated_at"), "updated_at")
        expires_at = normalize_expires_at(raw.get("expires_at"))
        scope = _str_list(raw.get("scope"), "scope")
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: {exc}") from None
    anchors_raw = raw.get("anchors") or []
    if not isinstance(anchors_raw, list):
        raise LivingKnowledgeError(f"{where}: anchors must be a list.")
    anchors = [_validate_stored_anchor(root, item, where) for item in anchors_raw]
    return {
        "id": record_id,
        "title": title,
        "scope": scope,
        "anchors": anchors,
        "expires_at": expires_at,
        "status": status,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _validate_pitfall(root: Path, raw: object, where: str) -> PitfallRecord:
    if not isinstance(raw, dict):
        raise LivingKnowledgeError(f"{where}: record must be a JSON object.")
    common = _validate_common(root, raw, where, PITFALL_STATUSES)
    try:
        symptom = _require_text(raw.get("symptom"), "symptom")
        prevention_rule = _require_text(raw.get("prevention_rule"), "prevention_rule")
        root_cause = _optional_text(raw.get("root_cause"), "root_cause")
        terms = _str_list(raw.get("terms"), "terms")
        count = raw.get("recurrence_count", 1)
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError(f"recurrence_count must be a positive integer, got {count!r}.")
    except ValueError as exc:
        raise LivingKnowledgeError(f"{where}: {exc}") from None
    guardrail_raw = raw.get("guardrail")
    guardrail = None if guardrail_raw is None else _validate_stored_guardrail(guardrail_raw, where)
    return {
        "id": common["id"],
        "title": common["title"],
        "symptom": symptom,
        "root_cause": root_cause,
        "prevention_rule": prevention_rule,
        "scope": common["scope"],
        "anchors": common["anchors"],
        "terms": terms,
        "recurrence_count": count,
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


def _read_jsonl(root: Path, filename: str, validator) -> list[dict]:
    path = control_root(root) / filename
    if not path.exists():
        return []
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise LivingKnowledgeError(f"{path}: not valid UTF-8: {exc}") from None
    records: list[dict] = []
    seen: set[str] = set()
    for lineno, line in enumerate(content.splitlines(), 1):
        if not line.strip():
            continue
        where = f"{path}:{lineno}"
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise LivingKnowledgeError(f"{where}: malformed JSON: {exc.msg}") from None
        record = validator(root, payload, where)
        if record["id"] in seen:
            raise LivingKnowledgeError(f"{where}: duplicate id {record['id']!r}.")
        seen.add(record["id"])
        records.append(record)
    return records


def _write_jsonl(root: Path, filename: str, records: Sequence[Mapping[str, Any]]) -> None:
    atomic_write_text(
        control_root(root) / filename,
        "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records),
    )


# ---------------------------------------------------------------------------
# Freshness verification
# ---------------------------------------------------------------------------


def _check_anchor(root: Path, anchor: Mapping[str, Any]) -> DriftDetail | None:
    relative = str(anchor["file"])
    candidate = (root / relative).resolve()
    if not is_safe_path(root, candidate):
        raise LivingKnowledgeError(f"Anchor path escapes the workspace: {relative!r}")
    expected = str(anchor["sha256"])
    if not candidate.is_file():
        return {
            "file": relative,
            "reason": "missing",
            "expected_sha256": expected,
            "actual_sha256": None,
            "detail": f"anchor missing: {relative} was deleted or moved",
        }
    try:
        actual = file_sha256(candidate)
    except OSError as exc:
        return {
            "file": relative,
            "reason": "unreadable",
            "expected_sha256": expected,
            "actual_sha256": None,
            "detail": f"anchor unreadable: {relative} ({exc.__class__.__name__}: {exc})",
        }
    if actual == expected:
        return None
    detail = f"anchor changed: {relative} (sha256 {expected[:12]} -> {actual[:12]})"
    quote, symbol = anchor.get("quote") or "", anchor.get("symbol") or ""
    if quote or symbol:
        region = _region(
            candidate.read_text(encoding="utf-8", errors="replace"),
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


def verify_record_freshness(
    workspace: Path | str,
    record: Mapping[str, Any],
    *,
    now: datetime | None = None,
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
    base_status = str(record.get("status") or "active")
    drift = [d for d in (_check_anchor(root, a) for a in record.get("anchors") or []) if d]
    reasons = [d["detail"] for d in drift]
    if base_status == "needs_review":
        reasons.append("marked needs_review in the store")
    expires_at = record.get("expires_at")
    is_expired = base_status == "expired" or bool(expires_at and moment >= expiry_cutoff(expires_at))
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
    return view


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def load_pitfalls(
    workspace: Path | str, *, now: datetime | None = None, verify: bool = True
) -> list[dict[str, Any]]:
    """Load ``.repobrain/pitfalls.jsonl`` in file order.

    ``verify=True`` returns :func:`verify_record_freshness` views with an extra
    ``source`` key; ``verify=False`` returns validated stored records.

    Raises:
        LivingKnowledgeError: Malformed line, schema violation, duplicate id or
            anchor path escaping the workspace.
    """
    root = _workspace_root(workspace)
    records = _read_jsonl(root, PITFALLS_FILENAME, _validate_pitfall)
    if not verify:
        return [dict(r) for r in records]
    return [
        {**verify_record_freshness(root, r, now=now), "source": f".repobrain/{PITFALLS_FILENAME}"}
        for r in records
    ]


def load_decisions(
    workspace: Path | str, *, now: datetime | None = None, verify: bool = True
) -> list[dict[str, Any]]:
    """Load ``.repobrain/decisions.jsonl`` (same contract as :func:`load_pitfalls`)."""
    root = _workspace_root(workspace)
    records = _read_jsonl(root, DECISIONS_FILENAME, _validate_decision)
    if not verify:
        return [dict(r) for r in records]
    return [
        {**verify_record_freshness(root, r, now=now), "source": f".repobrain/{DECISIONS_FILENAME}"}
        for r in records
    ]


def load_guardrails(workspace: Path | str) -> list[Guardrail]:
    """Load ``.repobrain/guardrails.json`` (``{"schema_version": 1, "guardrails": [...]}``)."""
    root = _workspace_root(workspace)
    path = control_root(root) / GUARDRAILS_FILENAME
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LivingKnowledgeError(f"{path}: malformed JSON: {exc}") from None
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        raise LivingKnowledgeError(f"{path}: expected an object with schema_version {SCHEMA_VERSION}.")
    items = payload.get("guardrails")
    if not isinstance(items, list):
        raise LivingKnowledgeError(f"{path}: 'guardrails' must be a list.")
    guardrails: list[Guardrail] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        guardrail = _validate_stored_guardrail(item, f"{path}#guardrails[{index}]")
        if guardrail["id"] in seen:
            raise LivingKnowledgeError(f"{path}: duplicate guardrail id {guardrail['id']!r}.")
        seen.add(guardrail["id"])
        guardrails.append(guardrail)
    return guardrails


def _sync_guardrails(root: Path, pitfalls: Sequence[PitfallRecord]) -> list[Guardrail]:
    """Rewrite guardrails.json from graduated pitfalls, keeping manual entries."""
    pitfall_ids = {p["id"] for p in pitfalls}
    merged: dict[str, Guardrail] = {
        g["id"]: g
        for g in load_guardrails(root)
        if not g.get("pitfall_id") or g["pitfall_id"] not in pitfall_ids
    }
    for pitfall in pitfalls:
        if pitfall["status"] == "graduated_to_guardrail" and pitfall.get("guardrail"):
            merged[pitfall["guardrail"]["id"]] = pitfall["guardrail"]  # type: ignore[index]
    ordered = [merged[key] for key in sorted(merged)]
    atomic_write_json(
        control_root(root) / GUARDRAILS_FILENAME,
        {"schema_version": SCHEMA_VERSION, "guardrails": ordered},
    )
    return ordered


def load_rules_md(workspace: Path | str) -> dict[str, str] | None:
    """Return ``{"path": ".repobrain/rules.md", "content": ...}`` or ``None`` if absent/empty."""
    path = control_root(_workspace_root(workspace)) / RULES_FILENAME
    if not path.is_file():
        return None
    content = path.read_text(encoding="utf-8", errors="replace").strip()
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
    path = control_root(_workspace_root(workspace)) / LEGACY_DECISIONS_RELPATH
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8", errors="replace")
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
        parts = _LEGACY_FIELD_RE.split(body)
        fields = {parts[i].casefold(): parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}
        decision = fields.get("decision") or body.strip() or heading
        rationale = fields.get("rationale", "")
        digest = hashlib.sha256(f"{heading}\n{decision}\n{rationale}".encode("utf-8")).hexdigest()[:10]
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
            }
        )
    return entries


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def _find_pitfall_match(
    existing: Sequence[PitfallRecord], candidate: Mapping[str, Any], explicit_id: str | None
) -> tuple[int, str, float | None] | None:
    ids = [p["id"] for p in existing]
    if explicit_id is not None:
        return (ids.index(explicit_id), "id", None) if explicit_id in ids else None
    if candidate["id"] in ids:
        return ids.index(candidate["id"]), "id", None
    keys = _scope_keys(candidate)
    scored = [
        (-score, pitfall["id"], index)
        for index, pitfall in enumerate(existing)
        if _scopes_overlap(keys, _scope_keys(pitfall))
        and (score := pitfall_similarity(candidate, pitfall)) >= SIMILARITY_THRESHOLD
    ]
    if not scored:
        return None
    negative_score, _, index = min(scored)
    return index, "similarity", -negative_score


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
    scope_glob: Sequence[str] | str | None = None,
    exclude_glob: Sequence[str] | str | None = None,
    case_sensitive: bool = True,
    guardrail_message: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Record a pitfall occurrence, merging recurrences and escalating at 2 hits.

    Matching order: ``pitfall_id`` (or the deterministic derived id) exact
    match, then the most similar pitfall with overlapping scope/anchor files
    whose bilingual similarity is ``>= SIMILARITY_THRESHOLD``.

    On a match: ``recurrence_count += 1``; scope/terms/anchors are merged
    (re-supplied anchors get fresh SHA-256s); empty text fields are filled;
    ``expires_at`` is replaced when given.  At ``recurrence_count >= 2`` the
    pitfall becomes ``graduated_to_guardrail`` with a deterministic guardrail.
    Supplying ``forbidden_regex``/``scope_glob``/``exclude_glob`` is an explicit
    guardrail and graduates immediately.  ``guardrails.json`` is re-synced.

    Returns:
        The verified pitfall view (see :func:`verify_record_freshness`) plus
        ``recording = {"action": "created"|"merged", "match": "id"|"similarity"|None,
        "similarity": float|None, "escalated": bool}``.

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
    scope_list = _redact_list(_str_list(scope, "scope"))
    terms_list = _redact_list(_str_list(terms, "terms"))
    expiry = normalize_expires_at(expires_at)
    if pitfall_id is not None:
        _validate_id(pitfall_id, "pitfall_id")
    built_anchors = [_build_anchor(root, item) for item in anchors or []]
    explicit_globs = _str_list(scope_glob, "scope_glob") or None
    explicit_excludes = _str_list(exclude_glob, "exclude_glob")
    explicit_regex = (forbidden_regex or "").strip() or None
    explicit_guardrail = bool(explicit_regex or explicit_globs or explicit_excludes)
    if explicit_regex is not None:
        _compile_forbidden(explicit_regex, case_sensitive)

    candidate: dict[str, Any] = {
        "id": pitfall_id or _derive_id("pitfall", title_text, symptom_text),
        "title": title_text,
        "symptom": symptom_text,
        "root_cause": cause_text,
        "prevention_rule": rule_text,
        "scope": scope_list,
        "anchors": built_anchors,
        "terms": terms_list,
    }

    with _store_lock(root):
        pitfalls = _read_jsonl(root, PITFALLS_FILENAME, _validate_pitfall)
        match = _find_pitfall_match(pitfalls, candidate, pitfall_id)
        if match is None:
            record: dict[str, Any] = {
                **candidate,
                "recurrence_count": 1,
                "expires_at": expiry,
                "status": "active",
                "guardrail": None,
                "created_at": stamp,
                "updated_at": stamp,
            }
            pitfalls.append(record)  # type: ignore[arg-type]
            previous_status = None
            match_kind, similarity = None, None
        else:
            index, match_kind, similarity = match
            record = dict(pitfalls[index])
            previous_status = record["status"]
            record["recurrence_count"] += 1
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
            record["updated_at"] = stamp
            pitfalls[index] = record  # type: ignore[assignment]

        current = record.get("guardrail")
        if explicit_guardrail:
            record["guardrail"] = _build_guardrail(
                root,
                record,
                forbidden_regex=explicit_regex,
                scope_glob=explicit_globs,
                exclude_glob=explicit_excludes,
                case_sensitive=case_sensitive,
                message=guardrail_message,
                source="explicit",
            )
        elif record["recurrence_count"] >= GUARDRAIL_RECURRENCE_THRESHOLD and (
            current is None or current.get("source") == "derived"
        ):
            record["guardrail"] = _build_guardrail(
                root,
                record,
                forbidden_regex=None,
                scope_glob=None,
                exclude_glob=None,
                case_sensitive=case_sensitive,
                message=guardrail_message,
                source="derived",
            )
        if record["guardrail"] is not None and (
            explicit_guardrail or record["recurrence_count"] >= GUARDRAIL_RECURRENCE_THRESHOLD
        ):
            record["status"] = "graduated_to_guardrail"

        _write_jsonl(root, PITFALLS_FILENAME, pitfalls)
        _sync_guardrails(root, pitfalls)

    view = verify_record_freshness(root, record, now=moment)
    view["source"] = f".repobrain/{PITFALLS_FILENAME}"
    view["recording"] = {
        "action": "created" if match is None else "merged",
        "match": match_kind,
        "similarity": similarity,
        "escalated": record["status"] == "graduated_to_guardrail"
        and previous_status != "graduated_to_guardrail",
    }
    return view


def _append_legacy_log(root: Path, moment: datetime, decision: str, rationale: str) -> str:
    """Mirror a decision into ``decisions/log.md`` using ``rb log-decision``'s format."""
    path = control_root(root) / LEGACY_DECISIONS_RELPATH
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    stamp = moment.strftime("%Y-%m-%d %H:%M:%S UTC")
    block = f"\n## {stamp}\n\n**Decision:** {decision}\n\n**Rationale:** {rationale}\n"
    atomic_write_text(path, existing + block)
    return f".repobrain/{LEGACY_DECISIONS_RELPATH}"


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
        _validate_id(decision_id, "decision_id")
    record_id = decision_id or _derive_id("decision", title_text, decision_text)
    expiry = normalize_expires_at(expires_at)
    invariants_list = None if invariants is None else _redact_list(_str_list(invariants, "invariants"))
    scope_list = None if scope is None else _redact_list(_str_list(scope, "scope"))
    built_anchors = None if anchors is None else [_build_anchor(root, item) for item in anchors]

    log_md: str | None = None
    with _store_lock(root):
        decisions = _read_jsonl(root, DECISIONS_FILENAME, _validate_decision)
        index = next((i for i, d in enumerate(decisions) if d["id"] == record_id), None)
        if index is None:
            record: dict[str, Any] = {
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
            record["updated_at"] = stamp
            decisions[index] = record  # type: ignore[assignment]
        _write_jsonl(root, DECISIONS_FILENAME, decisions)
        if index is None and also_append_log_md:
            log_md = _append_legacy_log(root, moment, decision_text, rationale_text)

    view = verify_record_freshness(root, record, now=moment)
    view["source"] = f".repobrain/{DECISIONS_FILENAME}"
    view["recording"] = {"action": "created" if index is None else "updated", "log_md": log_md}
    return view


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
    validator = _validate_pitfall if kind == "pitfall" else _validate_decision
    with _store_lock(root):
        records = _read_jsonl(root, filename, validator)
        index = next((i for i, r in enumerate(records) if r["id"] == record_id), None)
        if index is None:
            raise KeyError(f"No {kind} with id {record_id!r} in .repobrain/{filename}.")
        record = dict(records[index])
        record["anchors"] = [
            _build_anchor(
                root,
                {k: a[k] for k in ("file", "line", "end_line", "quote", "symbol") if a.get(k)},
            )
            for a in record["anchors"]
        ]
        if record["status"] == "needs_review":
            record["status"] = (
                "graduated_to_guardrail" if kind == "pitfall" and record.get("guardrail") else "active"
            )
        record["updated_at"] = _iso(moment)
        records[index] = record  # type: ignore[assignment]
        _write_jsonl(root, filename, records)
        if kind == "pitfall":
            _sync_guardrails(root, records)  # type: ignore[arg-type]
    view = verify_record_freshness(root, record, now=moment)
    view["source"] = f".repobrain/{filename}"
    return view


# ---------------------------------------------------------------------------
# Guardrail checking
# ---------------------------------------------------------------------------


def _iter_scan_files(root: Path, target_paths: Sequence[str | Path] | None) -> list[tuple[str, Path]]:
    starts: list[tuple[Path, str]] = []
    if target_paths is None:
        starts.append((root, ""))
    else:
        for raw in target_paths:
            resolved, relative = (
                (root, "") if str(raw).strip() in {".", "./"} else _resolve_inside(root, raw, what="Target")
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
        for dirpath, dirnames, filenames in os.walk(start, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not should_skip_dir(d))
            for name in filenames:
                path = Path(dirpath) / name
                if path.is_symlink() or not path.is_file():
                    continue
                found[path.relative_to(root).as_posix()] = path
    return sorted(found.items())


def _guardrail_core(guardrail: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        guardrail.get("forbidden_regex"),
        tuple(guardrail.get("scope_glob") or ()),
        tuple(guardrail.get("exclude_glob") or ()),
        guardrail.get("case_sensitive", True),
    )


def check_guardrails(
    workspace: Path | str,
    target_paths: Sequence[str | Path] | None = None,
    include_drifted: bool = True,
    *,
    now: datetime | None = None,
) -> GuardrailCheckResult:
    """Scan the workspace for guardrail violations (CI gate).

    Guardrails come from graduated pitfalls in ``pitfalls.jsonl`` (authoritative)
    plus manual entries in ``guardrails.json``.  Guardrails whose source pitfall
    is expired are not enforced; drifted ones are enforced only when
    ``include_drifted`` is true.  Both cases, missing regexes and out-of-sync
    files are reported in ``warnings``.  Skips ``SKIP_DIRS`` (``.git``,
    ``.repobrain``, ``node_modules``, ``__pycache__``, ...), symlinks, binary
    files (NUL byte) and files above ``MAX_SCAN_BYTES`` (with a warning).

    Raises:
        LivingKnowledgeError: A stored regex/glob is invalid.
        ValueError / FileNotFoundError: A target path is outside the workspace
            or missing.
    """
    root = _workspace_root(workspace)
    pitfalls = {p["id"]: p for p in load_pitfalls(root, now=now, verify=True)}
    warnings: list[str] = []
    specs: dict[str, Guardrail] = {}
    for pitfall in pitfalls.values():
        if pitfall["base_status"] != "graduated_to_guardrail":
            continue
        if pitfall.get("guardrail") is None:
            warnings.append(f"pitfall {pitfall['id']} is graduated_to_guardrail but has no guardrail spec.")
            continue
        specs[pitfall["guardrail"]["id"]] = pitfall["guardrail"]
    for guardrail in load_guardrails(root):
        if guardrail["id"] in specs:
            if _guardrail_core(guardrail) != _guardrail_core(specs[guardrail["id"]]):
                warnings.append(
                    f"guardrail {guardrail['id']}: guardrails.json is out of sync with pitfalls.jsonl; "
                    "using pitfalls.jsonl."
                )
            continue
        source = pitfalls.get(guardrail.get("pitfall_id") or "")
        if source is not None and source["base_status"] != "graduated_to_guardrail":
            warnings.append(
                f"guardrail {guardrail['id']}: source pitfall {source['id']} is not graduated "
                f"(base status {source['base_status']}); not enforced."
            )
            continue
        specs[guardrail["id"]] = guardrail

    active: list[tuple[Guardrail, re.Pattern[str], dict | None]] = []
    for guardrail_id in sorted(specs):
        guardrail = specs[guardrail_id]
        source = pitfalls.get(guardrail.get("pitfall_id") or "")
        if source is None and guardrail.get("pitfall_id"):
            warnings.append(
                f"guardrail {guardrail_id}: source pitfall {guardrail['pitfall_id']} not found in "
                f"{PITFALLS_FILENAME}."
            )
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
        regex = guardrail.get("forbidden_regex")
        if not regex:
            warnings.append(f"guardrail {guardrail_id}: no forbidden_regex; nothing to enforce.")
            continue
        try:
            compiled = _compile_forbidden(regex, guardrail.get("case_sensitive", True))
        except ValueError as exc:
            raise LivingKnowledgeError(f"guardrail {guardrail_id}: {exc}") from None
        active.append((guardrail, compiled, source))

    violations: list[GuardrailViolation] = []
    checked_files = 0
    if active:
        for relative, path in _iter_scan_files(root, target_paths):
            applicable = [
                item
                for item in active
                if any(glob_match(relative, g) for g in item[0]["scope_glob"])
                and not any(glob_match(relative, g) for g in item[0]["exclude_glob"])
            ]
            if not applicable:
                continue
            size = path.stat().st_size
            if size > MAX_SCAN_BYTES:
                warnings.append(f"skipped {relative}: {size} bytes exceeds MAX_SCAN_BYTES={MAX_SCAN_BYTES}.")
                continue
            data = path.read_bytes()
            if b"\x00" in data[:8192]:
                continue  # Binary file.
            checked_files += 1
            for lineno, line in enumerate(data.decode("utf-8", errors="replace").splitlines(), 1):
                for guardrail, compiled, source in applicable:
                    if compiled.search(line) is None:
                        continue
                    violations.append(
                        {
                            "guardrail_id": guardrail["id"],
                            "pitfall_id": guardrail.get("pitfall_id"),
                            "title": guardrail["title"],
                            "file": relative,
                            "line": lineno,
                            "snippet": redact_secrets(line.strip())[:240],
                            "forbidden_regex": compiled.pattern,
                            "prevention_rule": source["prevention_rule"] if source else "",
                            "message": guardrail["message"],
                        }
                    )
    violations.sort(key=lambda v: (v["file"], v["line"], v["guardrail_id"]))
    passed = not violations
    return {
        "status": "PASS" if passed else "FAIL",
        "passed": passed,
        "exit_code": 0 if passed else 1,
        "checked_guardrails": len(active),
        "checked_files": checked_files,
        "violations": violations,
        "warnings": warnings,
    }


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
            elif _keys_overlap(path, key) or (("*" in key or "?" in key) and glob_match(path, key)):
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
    for symbol in symbols:
        if symbol.casefold() in names:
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
    now: datetime | None = None,
) -> dict[str, Any]:
    """Retrieve the highest-priority living knowledge for a task.

    Matching uses scope/anchor path prefixes (``paths``), exact names
    (``symbols`` against scope, anchor symbols and terms), literal terms in the
    query and bilingual token overlap.  With no query, paths or symbols every
    record matches.  Ordering: fresh graduated guardrails, fresh active items,
    ``needs_review``, ``expired``; then score; then id.  Every matched stale
    item yields a warning even when it falls outside the ``max_*`` limits.

    Returns:
        ``{"query", "paths", "symbols", "rules": {"path", "content",
        "truncated"} | None, "pitfalls": [...], "decisions": [...],
        "guardrails": [...], "warnings": [...], "counts": {...}}``.  Pitfalls and
        decisions are verified views with ``score`` and ``match_reasons``;
        legacy ``decisions/log.md`` entries carry ``legacy=True``.
    """
    root = _workspace_root(workspace)
    moment = _utc_now(now)
    path_list: list[str] = []
    for raw in paths or []:
        try:
            _, relative = _resolve_inside(root, raw, what="Query")
        except ValueError:
            relative = str(raw).strip().removeprefix("./").rstrip("/")  # Non-path module names.
        if relative and relative not in path_list:
            path_list.append(relative)
    symbol_list = _str_list(list(symbols or []), "symbols")
    query_text = (query or "").strip()
    query_cf = query_text.casefold()
    query_tokens = text_features(query_cf)
    match_all = not (query_text or path_list or symbol_list)

    pitfalls = load_pitfalls(root, now=moment, verify=True)
    decisions = load_decisions(root, now=moment, verify=True)
    known = {(_squash(d["decision"]), _squash(d["rationale"])) for d in decisions}
    for entry in load_legacy_decisions_md(root):
        if (_squash(entry["decision"]), _squash(entry["rationale"])) in known:
            continue
        view = verify_record_freshness(root, entry, now=moment)
        view["source"] = f".repobrain/{LEGACY_DECISIONS_RELPATH}"
        decisions.append(view)

    warnings: list[str] = []

    min_score = 1 if len(query_tokens) == 1 and not path_list and not symbol_list else MIN_QUERY_SCORE

    def _rank(kind: str, records: list[dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], int]:
        matched = []
        for record in records:
            if match_all:
                score, reasons = 1, ["all"]
            else:
                score, reasons = _score_record(record, query_cf, query_tokens, path_list, symbol_list)
                if score < min_score:
                    continue
            matched.append({**record, "score": score, "match_reasons": reasons})
        matched.sort(key=lambda r: (_tier(r), -r["score"], r["id"]))
        for record in matched:
            warning = _stale_warning(kind, record)
            if warning:
                warnings.append(warning)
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
    for guardrail in load_guardrails(root):
        if guardrail["id"] in seen_guardrails or (guardrail.get("pitfall_id") in pitfall_ids):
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
    if include_rules:
        loaded = load_rules_md(root)
        if loaded is not None:
            content = loaded["content"]
            truncated = len(content) > max_rules_chars
            rules = {
                "path": loaded["path"],
                "content": content[:max_rules_chars] if truncated else content,
                "truncated": truncated,
            }

    return {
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
    }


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
            now=now,
        )
    )

