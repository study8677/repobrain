"""Bounded serialization of agent evidence. Relation indexes are response-local."""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

MAX_BUDGET = 100000


def _size(obj: object) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _insert_living_knowledge_top(out: dict, lk: dict[str, Any]) -> dict:
    """Place ``living_knowledge`` right after ``schema`` (top of serialized JSON)."""
    ordered: dict[str, Any] = {}
    if "schema" in out:
        ordered["schema"] = out["schema"]
    ordered["living_knowledge"] = lk
    for key, value in out.items():
        if key not in ("schema", "living_knowledge"):
            ordered[key] = value
    return ordered


def _truncate_rule_entry(rule: dict[str, Any], available: int) -> dict[str, Any] | None:
    """Find the longest allowed prefix of an oversized rules.md entry."""
    content = str(rule.get("content") or "")
    if not content:
        return None
    shell = {**rule, "content": "", "truncated": True}
    if _size(shell) + 16 > available:
        return None
    lo, hi = 1, len(content)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = {**rule, "content": content[:mid].rstrip(), "truncated": True}
        if _size(candidate) <= available:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best < 16:
        return None
    return {**rule, "content": content[:best].rstrip(), "truncated": True}


def _compact_living_item(field: str, item: Any) -> Any | None:
    """Strip non-essential diagnostic metadata while keeping all safety/freshness fields."""
    if not isinstance(item, dict):
        return None
    if field == "pitfalls":
        # Only fresh reminders reach context. Prefer the actionable text over duplicate flags.
        keep = (
            "id", "title", "tag", "status", "is_fresh",
            "recurrence_count", "prevention_rule", "repo",
        )
    elif field == "decisions":
        keep = (
            "id", "title", "tag", "priority", "status", "base_status",
            "is_fresh", "is_drifted", "is_expired", "decision",
            "invariants", "legacy", "drift_reasons", "expires_at", "repo",
        )
    else:
        return None
    compact = {k: item[k] for k in keep if k in item}
    return compact if len(compact) < len(item) else None


def pack_reminders(out: dict, living: dict[str, Any], budget: int) -> dict:
    """Add optional reminders only when they fit alongside the first code unit."""
    fields = ("warnings", "pitfalls", "decisions", "rules")
    lk: dict[str, Any] = {
        "priority": "highest",
        **{key: [] for key in fields},
        "omitted": sum(len(living.get(key, [])) for key in fields),
    }
    packed = _insert_living_knowledge_top(out, lk)
    used = _size(packed)
    if used > budget:
        return out

    def append(field: str, item: Any) -> None:
        nonlocal used
        # Rules historically fit before decrementing omitted. Other reminders
        # may use the digit saved immediately at boundaries such as 10 -> 9.
        count = lk["omitted"]
        delta = len(str(count - 1)) - len(str(count))
        comma = int(bool(lk[field]))
        available = budget - used - comma - (0 if field == "rules" else delta)
        cost = _size(item)
        if cost > available:
            item = (
                _truncate_rule_entry(item, available) if field == "rules"
                else _compact_living_item(field, item)
            )
            if item is None or (cost := _size(item)) > available:
                return
        lk[field].append(item)
        lk["omitted"] = count - 1
        used += comma + cost + delta

    for field in fields:
        for item in living.get(field, []):
            append(field, item)
    return packed


def _pack(
    out: dict,
    items: list[dict],
    links: list[dict],
    effects: list[dict],
    budget: int,
    *,
    living_knowledge: dict[str, Any] | None = None,
) -> dict:
    """Clip whole rows, never truncate a snippet or emit dangling relation references."""
    out.update(
        evidence=[],
        links=[],
        impact=[],
        omitted=out["matches"],
        omitted_links=len(links),
        omitted_impact=len(effects),
    )
    used = _size(out)
    if used > budget:
        raise ValueError(
            f"Budget too small for repository status ({used} characters). Increase --budget."
        )
    if living_knowledge is not None:
        remaining = budget - _size(out)
        reserve = next((cost for row in items if (cost := _size(row)) <= remaining), 0)
        out = pack_reminders(out, living_knowledge, budget - reserve)
        used = _size(out)
    # Evidence IDs are positions within this response. Stable refs are only for expansion.
    by_index = {}
    pending = defaultdict(list)
    for field, rows, keys in (
        ("impact", effects, ("via", "index")),
        ("links", links, ("source", "target")),
    ):
        for row in rows:
            pending[max(row[k] for k in keys)].append((field, row, keys))
    for index, item in enumerate(items):
        # Every row but the first in its array also costs a comma.
        cost = _size(item) + bool(out["evidence"])
        if used + cost > budget:
            continue
        by_index[index] = len(out["evidence"])
        used += cost
        out["evidence"].append(item)
        out["omitted"] -= 1
        # Preserve each edge as soon as its endpoints fit, before unrelated text.
        for field, row, keys in pending[index]:
            if not all(row[k] in by_index for k in keys):
                continue
            mapped = {**row, **{k: by_index[row[k]] for k in keys}}
            cost = _size(mapped) + bool(out[field])
            if used + cost <= budget:
                out[field].append(mapped)
                out["omitted_" + field] -= 1
                used += cost
    return out
