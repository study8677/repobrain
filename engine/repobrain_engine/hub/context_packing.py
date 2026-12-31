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


def _fit_rule_entry(out: dict, lk: dict[str, Any], rule: dict[str, Any], max_total_size: int) -> bool:
    """Pack a rules.md entry whole or cleanly truncated to stay within ``max_total_size``."""
    lk["rules"].append(rule)
    if _size(out) <= max_total_size:
        return True
    lk["rules"].pop()
    content = str(rule.get("content") or "")
    if not content:
        return False
    shell = {**rule, "content": "", "truncated": True}
    lk["rules"].append(shell)
    shell_size = _size(out)
    lk["rules"].pop()
    if shell_size + 16 > max_total_size:
        return False
    lo, hi = 1, len(content)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = {**rule, "content": content[:mid].rstrip(), "truncated": True}
        lk["rules"].append(candidate)
        fits = _size(out) <= max_total_size
        lk["rules"].pop()
        if fits:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best < 16:
        return False
    lk["rules"].append({**rule, "content": content[:best].rstrip(), "truncated": True})
    return True


def _compact_living_item(field: str, item: Any) -> Any | None:
    """Strip non-essential diagnostic metadata while keeping all safety/freshness fields."""
    if not isinstance(item, dict):
        return None
    if field == "pitfalls":
        keep = (
            "id", "title", "tag", "priority", "status", "base_status",
            "is_fresh", "is_drifted", "is_expired", "was_graduated",
            "recurrence_count", "prevention_rule", "guardrail",
            "drift_reasons", "expires_at", "repo",
        )
    elif field == "decisions":
        keep = (
            "id", "title", "tag", "priority", "status", "base_status",
            "is_fresh", "is_drifted", "is_expired", "decision",
            "invariants", "legacy", "drift_reasons", "expires_at", "repo",
        )
    elif field == "guardrails":
        keep = (
            "id", "pitfall_id", "title", "matcher", "forbidden_calls", "forbidden_regex", "scope_glob",
            "exclude_glob", "case_sensitive", "match_comments", "pitfall_status", "is_fresh", "repo",
        )
    else:
        return None
    compact = {k: item[k] for k in keep if k in item}
    return compact if len(compact) < len(item) else None


def pack_policy(out: dict, living: dict[str, Any], budget: int) -> dict:
    """Reserve the smallest complete policy before considering any evidence.

    Linked matchers live on the pitfall. The guardrails array indexes them by
    repository and ID. Standalone matchers carry their own scope and exclusions.
    """
    lk: dict[str, Any] = {
        "priority": "highest",
        "guardrails": [],
        "pitfalls": [],
        "decisions": [],
        "rules": [],
        "warnings": [],
        "omitted": sum(len(living.get(key, [])) for key in ("decisions", "rules", "warnings"))
        + sum(not p.get("guardrail") for p in living.get("pitfalls", [])),
    }
    packed = _insert_living_knowledge_top(out, lk)
    linked = set()
    for pitfall in living.get("pitfalls", []):
        if not pitfall.get("guardrail"):
            continue
        linked.add((pitfall.get("repo"), pitfall["guardrail"]["id"]))
        required = ("id", "repo", "tag", "priority", "status", "was_graduated", "guardrail")
        lk["pitfalls"].append({k: pitfall[k] for k in required if k in pitfall})
    for rule in living.get("guardrails", []):
        if (rule.get("repo"), rule["id"]) in linked:
            ref = {k: rule[k] for k in ("id", "repo", "pitfall_id", "pitfall_status", "is_fresh") if k in rule}
            ref["enforced"] = rule.get("pitfall_status") != "expired"
            lk["guardrails"].append(ref)
        else:
            lk["guardrails"].append(_compact_living_item("guardrails", rule) or rule)
    size = _size(packed)
    if size > budget:
        raise ValueError(
            f"Budget too small for repository status and living knowledge policy ({size} characters). "
            "Increase --budget."
        )
    return packed


def pack_reminders(out: dict, living: dict[str, Any], budget: int) -> None:
    """Use only space left after mandatory matchers and the first code unit."""
    lk = out["living_knowledge"]
    policy = {(p.get("repo"), p["id"]): p for p in living.get("pitfalls", []) if p.get("guardrail")}
    standalone = {
        (g.get("repo"), g["id"]): g for g in living.get("guardrails", []) if not g.get("pitfall_id")
    }
    optional = [p for p in living.get("pitfalls", []) if not p.get("guardrail")]
    decisions = living.get("decisions", [])
    rules = living.get("rules", [])
    warnings = living.get("warnings", [])

    def append(field: str, item: Any) -> None:
        lk["omitted"] -= 1
        lk[field].append(item)
        if _size(out) <= budget:
            return
        compact = _compact_living_item(field, item)
        if compact is not None:
            lk[field][-1] = compact
            if _size(out) <= budget:
                return
        lk[field].pop()
        lk["omitted"] += 1

    for warning in warnings:
        append("warnings", warning)

    # Restore optional review details when they fit, without duplicating matchers.
    for field, originals in (("pitfalls", policy), ("guardrails", standalone)):
        for index, compact in enumerate(lk[field]):
            original = originals.get((compact.get("repo"), compact["id"]))
            if original:
                lk[field][index] = original
                if _size(out) > budget:
                    lk[field][index] = compact

    for pitfall in optional:
        append("pitfalls", pitfall)
    for decision in decisions:
        append("decisions", decision)
    for rule in rules:
        if _fit_rule_entry(out, lk, rule, budget):
            lk["omitted"] -= 1

    # Stale linked rules were reserved up front but must follow fresh reminders.
    lk["pitfalls"].sort(key=lambda p: {"needs_review": 1, "expired": 2}.get(p["status"], 0))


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
        out = pack_policy(out, living_knowledge, budget)
        remaining = budget - _size(out)
        reserve = next((cost for row in items if (cost := _size(row)) <= remaining), 0)
        pack_reminders(out, living_knowledge, budget - reserve)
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
