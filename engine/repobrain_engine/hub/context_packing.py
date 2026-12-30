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
            "pitfall_status", "is_fresh", "repo",
        )
    else:
        return None
    compact = {k: item[k] for k in keep if k in item}
    return compact if len(compact) < len(item) else None


def pack_living_knowledge(
    out: dict,
    living: dict[str, Any],
    budget: int,
    *,
    has_evidence: bool = False,
) -> dict:
    """Pack living knowledge at highest priority before any code evidence.

    Order inside ``living_knowledge``:
      1. Explicit freshness warnings (``needs_review`` / ``expired``)
      2. Fresh graduated guardrails (pitfalls + guardrail specs) and standalone guardrails
      3. Fresh active pitfalls and advisory reminders
      4. Fresh active decisions (including legacy ``decisions/log.md``)
      5. Stale (``needs_review`` then ``expired``) pitfalls, decisions and drifted guardrails
      6. Project rules (``.repobrain/rules.md``), cleanly truncated if needed

    Always respects ``budget`` without raising unless even the empty shell cannot fit.
    """
    lk: dict[str, Any] = {
        "priority": "highest",
        "guardrails": [],
        "pitfalls": [],
        "decisions": [],
        "rules": [],
        "warnings": [],
        "omitted": 0,
    }
    packed = _insert_living_knowledge_top(out, lk)
    if _size(packed) > budget:
        raise ValueError(
            f"Budget too small for repository status and living knowledge ({_size(packed)} characters). "
            "Increase --budget."
        )

    def _try_append(field: str, item: Any) -> bool:
        lk[field].append(item)
        if _size(packed) <= budget:
            return True
        lk[field].pop()
        compact = _compact_living_item(field, item)
        if compact is not None:
            lk[field].append(compact)
            if _size(packed) <= budget:
                return True
            lk[field].pop()
        lk["omitted"] += 1
        return False

    # 1. Freshness warnings first so stale/expired status is never hidden.
    for warning in living.get("warnings") or []:
        _try_append("warnings", warning)

    guardrails = list(living.get("guardrails") or [])
    guardrail_by_key: dict[tuple[str | None, str], dict[str, Any]] = {
        (g.get("repo"), str(g["id"])): g for g in guardrails
    }
    placed_guardrails: set[tuple[str | None, str]] = set()

    pitfalls = list(living.get("pitfalls") or [])
    decisions = list(living.get("decisions") or [])

    # 2. Fresh graduated guardrails (highest priority). Pack each graduated pitfall
    #    together with its matching guardrail entry so tight budgets keep both.
    for pitfall in pitfalls:
        if pitfall.get("status") != "graduated_to_guardrail":
            continue
        embedded = pitfall.get("guardrail")
        matched_guardrail: dict[str, Any] | None = None
        if isinstance(embedded, dict) and embedded.get("id"):
            gkey = (pitfall.get("repo"), str(embedded["id"]))
            if gkey in guardrail_by_key and gkey not in placed_guardrails:
                placed_guardrails.add(gkey)
                matched_guardrail = guardrail_by_key[gkey]
        if matched_guardrail is None:
            _try_append("pitfalls", pitfall)
            continue
        lk["pitfalls"].append(pitfall)
        lk["guardrails"].append(matched_guardrail)
        if _size(packed) <= budget:
            continue
        lk["pitfalls"].pop()
        lk["guardrails"].pop()
        compact_p = _compact_living_item("pitfalls", pitfall) or pitfall
        compact_g = _compact_living_item("guardrails", matched_guardrail) or matched_guardrail
        lk["pitfalls"].append(compact_p)
        lk["guardrails"].append(compact_g)
        if _size(packed) <= budget:
            continue
        # The embedded rule carries the same matcher and scope.
        lk["guardrails"][-1] = {k: v for k, v in compact_g.items() if k == "id" or embedded.get(k) != v}
        if _size(packed) <= budget:
            continue
        lk["pitfalls"].pop()
        lk["guardrails"].pop()
        _try_append("pitfalls", pitfall)
        _try_append("guardrails", matched_guardrail)

    for guardrail in guardrails:
        gkey = (guardrail.get("repo"), str(guardrail["id"]))
        if gkey in placed_guardrails or not guardrail.get("is_fresh", True):
            continue
        placed_guardrails.add(gkey)
        _try_append("guardrails", guardrail)

    # 3. Fresh active pitfalls and advisory reminders.
    for pitfall in pitfalls:
        if pitfall.get("status") in ("active", "advisory_reminder"):
            _try_append("pitfalls", pitfall)

    # 4. Fresh active decisions (structured + legacy log.md).
    for decision in decisions:
        if decision.get("status") == "active":
            _try_append("decisions", decision)

    # 5. Stale items (needs_review, then expired) with explicit markers preserved.
    for status in ("needs_review", "expired"):
        for pitfall in pitfalls:
            if pitfall.get("status") == status:
                _try_append("pitfalls", pitfall)
        for decision in decisions:
            if decision.get("status") == status:
                _try_append("decisions", decision)
        if status == "needs_review":
            for guardrail in guardrails:
                gkey = (guardrail.get("repo"), str(guardrail["id"]))
                if gkey not in placed_guardrails:
                    placed_guardrails.add(gkey)
                    _try_append("guardrails", guardrail)

    # 6. Project rules (.repobrain/rules.md). Reserve modest evidence headroom on
    #    generous budgets so a multi-KB rules.md does not starve all code hits.
    rules = list(living.get("rules") or [])
    if rules:
        reserve = min(600, budget // 4) if (has_evidence and budget >= 2000) else 0
        for rule in rules:
            used_now = _size(packed)
            target_limit = budget - reserve if used_now + reserve < budget else budget
            if not _fit_rule_entry(packed, lk, rule, target_limit):
                if target_limit < budget and _fit_rule_entry(packed, lk, rule, budget):
                    continue
                lk["omitted"] += 1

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
        out = pack_living_knowledge(out, living_knowledge, budget, has_evidence=bool(items))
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
