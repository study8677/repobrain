"""Workspace-relative path hints shared by Ask and context scoring."""
from __future__ import annotations

import logging
import re
from functools import cache
from pathlib import Path

import regex

logger = logging.getLogger(__name__)

# Keep combining marks in the spelling supplied by the user, including Indic
# vowel signs. Capture line references separately so they never become hints.
_PATH_CHARS = r"\p{L}\p{N}\p{M}\p{So}_\u200c\u200d.-"
_PATH_HINT_RE = regex.compile(
    rf"(?<![:/\\{_PATH_CHARS}])(?P<path>(?:[{_PATH_CHARS}]++[/\\]++)++[{_PATH_CHARS}]*+)"
    r"(?::\d+(?:-\d+)?|#L\d+(?:-L?\d+)?)?"
)
_CJK_PREFIX = regex.compile(r"^[\p{Han}\p{Hiragana}\p{Katakana}]+")
_CJK_SUFFIX = regex.compile(
    r"\.[A-Za-z][A-Za-z0-9]*(?P<prose>[\p{Han}\p{Hiragana}\p{Katakana}][^/.]*)\Z"
)
_GENERIC_PATH_ROOTS = frozenset(
    {"src", "lib", "pkg", "app", "apps", "packages", "engine", "cli", "tests", "test"}
)
_MODULE_SUFFIXES = (
    ".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".rb"
)


def _question_path_hints(question: str, workspace: Path | None) -> tuple[list[str], str]:
    """Extract and sanitize the same spans, probing only ambiguous CJK boundaries."""
    hints: dict[str, None] = {}

    @cache
    def root_names() -> set[str]:
        # When prose and the entire root share a script there is no lexical
        # boundary. Read the names once instead of probing every possible cut.
        if workspace is None:
            return set()
        try:
            return {entry.name for entry in workspace.iterdir()}
        except OSError as exc:
            logger.debug("ask: unavailable workspace names (%s)", type(exc).__name__)
            return set()

    @cache
    def root_start(first: str, leading: int) -> int:
        # Prose can also touch a mixed root such as 中文src. Only discard
        # characters from the leading CJK run, never an ASCII path segment.
        default = 0 if leading == len(first) else leading
        return min(
            (len(first) - len(name) for name in root_names()
             if len(first) - len(name) <= leading and first.endswith(name)),
            default=default,
        )

    @cache
    def exists(candidate: str) -> bool:
        if workspace is None or ".." in candidate.split("/"):
            return False
        try:
            # Strict resolution checks existence and containment in one pass.
            target = (workspace / candidate).resolve(strict=True)
            return target.is_relative_to(workspace.resolve())
        except (FileNotFoundError, NotADirectoryError):
            return False
        except (OSError, RuntimeError) as exc:
            logger.debug("ask: unavailable path hint (%s)", type(exc).__name__)
            return False

    def replace(match: regex.Match) -> str:
        raw = match["path"].replace("\\", "/")
        if ".." in raw.split("/") or "//" in raw:
            return match[0]
        raw = raw.rstrip(".")

        # A real mixed-script name wins over an inferred prose boundary. Try
        # each side independently when prose touches both ends of the path.
        leading = _CJK_PREFIX.match(raw)
        trailing = _CJK_SUFFIX.search(raw)
        start = leading.end() if leading else 0
        if start:
            start = root_start(raw.partition("/")[0], start)
        end = trailing.start("prose") if trailing else len(raw)
        if (start or trailing) and exists(raw):
            start, end = 0, len(raw)
        elif start and trailing:
            if exists(raw[:end]):
                start = 0
            elif exists(raw[start:]):
                end = len(raw)

        path = re.sub(r"^(?:\./)+", "", raw[start:end]).rstrip("/")
        if not path or ".." in path.split("/"):
            return match[0]
        hints[path] = None
        useful: list[str] = []
        for idx, part in enumerate(path.split("/")):
            if idx == 0 and part.casefold() in _GENERIC_PATH_ROOTS:
                continue
            stem = part
            for suffix in _MODULE_SUFFIXES:
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            if stem and stem not in ("__init__", "index", "main"):
                useful.append(stem)
        return raw[:start] + " ".join(useful) + raw[end:]

    sanitized = _PATH_HINT_RE.sub(replace, question)
    return list(hints), sanitized
