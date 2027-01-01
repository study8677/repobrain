"""Compare bilingual descriptions and source scopes to identify recurring pitfalls."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from .models import (
    MAX_GLOB_CHARS,
    SIMILARITY_THRESHOLD,
    LivingKnowledgeError,
    PitfallRecord,
)

_WORD_RE = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
_EN_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "do",
        "does",
        "for",
        "from",
        "how",
        "in",
        "into",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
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
            word = word[: -len(ending)]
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
    grams = {compact[i : i + size] for i in range(len(compact) - size + 1)} if size else set()
    return tokens, grams


def _affinity(left: Mapping[str, Any], right: Mapping[str, Any]) -> str | None:
    """File and symbol conflicts override a common broad scope or generated ID."""
    a, b = left.get("anchors") or [], right.get("anchors") or []
    if a and b:
        shared = {x["file"] for x in a} & {x["file"] for x in b}
        compatible = False
        for path in shared:
            ls, rs = [
                {x["symbol"] for x in group if x["file"] == path and x.get("symbol")} for group in (a, b)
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
        bonus = {"same file and symbol": 0.20, "same file": 0.12, "overlapping scope": 0.07}.get(affinity, 0)
        score += bonus * (1 - score**3)
    reason = (
        f"{affinity}, token Dice {tokens:.2f}, trigram Dice {chars:.2f}, "
        f"root cause Dice {scores['root_cause']:.2f}"
    )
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


def glob_match(path: str, pattern: str) -> bool:
    """Match a workspace-relative POSIX path against a scope glob.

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
