"""Capture, validate and relocate production source anchors without changing stored evidence."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import ValidationError

from .._source_paths import is_test_path
from ..contracts import EvidenceSpan
from ..living_anchors import AnchorSource, validate_declaration
from .files import _resolve_inside
from .models import (
    Anchor,
    DriftDetail,
    LivingKnowledgeError,
    _optional_text,
    _redact,
    _reject_secret,
    _squash,
)

PYTHON_SUFFIXES = {".py", ".pyi", ".pyw"}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ANCHOR_STRING_RE = re.compile(r"^(?P<file>.+?)(?::(?P<line>\d+)(?:-(?P<end>\d+))?)?$")
_TEST_ONLY_ANCHORS = "Test-only anchors are excluded. Supply at least one production source file."
_ANCHOR_INPUT_KEYS = frozenset(
    {"file", "path", "line", "start_line", "end_line", "quote", "excerpt", "symbol", "sha256", "declaration"}
)


def file_sha256(path: Path) -> str:
    """Return the SHA-256 of a file with CRLF normalised to LF."""
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _region(text: str, line: int | None, end_line: int | None) -> str:
    if line is None:
        return text
    lines = text.splitlines()
    return "\n".join(lines[line - 1 : (end_line or line)])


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
            raise ValueError(f"Anchor {relative}:{line}-{end_line} is outside the file ({line_count} lines).")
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


def _check_anchor(
    root: Path,
    anchor: dict[str, Any],
    sources: dict[str, AnchorSource],
) -> DriftDetail | None:
    relative = str(anchor["file"])
    expected = str(anchor["sha256"])
    try:
        if relative not in sources:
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
                relocated["line"],
                relocated["end_line"],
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
