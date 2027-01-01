"""Rank source-linked lessons and decisions and select fresh recurring context reminders."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any

from ..living_anchors import AnchorSource
from . import store
from .files import _read_snapshot, _resolve_inside, _workspace_root
from .lifecycle import verify_record_freshness
from .markdown import (
    _aligned_decisions,
    load_legacy_decisions_md,
    load_rules_md,
    render_living_knowledge_markdown,
)
from .models import (
    DECISIONS_FILENAME,
    DEFAULT_HALF_LIFE_DAYS,
    DEFAULT_MAX_RULES_CHARS,
    LEGACY_DECISIONS_RELPATH,
    MAX_GLOB_CHARS,
    MIN_QUERY_SCORE,
    PITFALLS_FILENAME,
    _redact_output,
    _str_list,
    _utc_now,
)
from .similarity import _keys_overlap, _scope_keys, text_features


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
    for path in paths:
        best = 0
        for key in keys:
            if path == key:
                best = max(best, 40)
            elif _keys_overlap(path, key):
                best = max(best, 25)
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
        strong_text = " ".join(
            [record.get("title") or "", *(record.get("terms") or []), *(record.get("scope") or [])]
        )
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
    return {"needs_review": 1, "expired": 2}.get(record["status"], 0)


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


def select_recurring_pitfalls(ranked: Sequence[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Apply the budget to fresh recurring lessons only, preserving relevance order."""
    recurring = (p for p in ranked if p["is_fresh"] and p["recurrence_count"] >= 2)
    return list(islice(recurring, max(0, limit)))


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
    include_decisions: bool = True,
) -> dict[str, Any]:
    """Rank advice by freshness, path, symbol and bilingual text matches.

    Empty queries list all records. Recurring-only queries still warn about
    matching stale items even if they are filtered out or exceed the limit.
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
        return (
            store._read_store(root, PITFALLS_FILENAME).records,
            store._read_store(root, DECISIONS_FILENAME).records if include_decisions else [],
            load_legacy_decisions_md(root) if include_decisions else [],
            load_rules_md(root) if include_rules else None,
        )

    pitfalls, decisions, legacy, loaded = _read_snapshot(root, snapshot)
    _, legacy_only = _aligned_decisions(decisions, legacy)
    decisions.extend(legacy_only)
    sources: dict[str, AnchorSource] = {}
    min_score = 1 if len(query_tokens) == 1 and not path_list and not symbol_list else MIN_QUERY_SCORE

    def _rank(kind: str, records: list[dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], int]:
        filename = PITFALLS_FILENAME if kind == "pitfall" else DECISIONS_FILENAME
        matched = []
        for record in records:
            if match_all:
                score, reasons = 1, ["all"]
            else:
                score, reasons = _score_record(record, query_cf, query_tokens, path_list, symbol_list)
                if score < min_score:
                    continue
            # Validate the whole store, but only open source files for relevant lessons.
            view = verify_record_freshness(
                root, record, now=moment, half_life_days=half_life_days, _sources=sources
            )
            source = LEGACY_DECISIONS_RELPATH if record.get("legacy") else filename
            view.update(source=f".repobrain/{source}", score=score, match_reasons=reasons)
            matched.append(view)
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

    rules = None
    if loaded is not None:
        content = loaded["content"]
        truncated = len(content) > max_rules_chars
        rules = {
            "path": loaded["path"],
            "content": content[:max_rules_chars] if truncated else content,
            "truncated": truncated,
        }

    return _redact_output(
        {
            "query": query_text,
            "paths": path_list,
            "symbols": symbol_list,
            "rules": rules,
            "pitfalls": top_pitfalls,
            "decisions": top_decisions,
            "warnings": warnings,
            "counts": {
                "pitfalls_matched": pitfall_count,
                "decisions_matched": decision_count,
                "pitfalls_returned": len(top_pitfalls),
                "decisions_returned": len(top_decisions),
            },
        }
    )


def list_pitfalls(
    workspace: Path | str,
    query: str = "",
    *,
    paths: Sequence[str] | None = None,
    symbols: Sequence[str] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """List verified lessons, including one-off reports, independently of other stores."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100.")
    result = query_living_knowledge(
        workspace,
        query,
        paths=paths,
        symbols=symbols,
        max_pitfalls=limit,
        include_rules=False,
        include_decisions=False,
    )
    return {
        "pitfalls": result["pitfalls"],
        "matched": result["counts"]["pitfalls_matched"],
        "warnings": result["warnings"],
    }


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
