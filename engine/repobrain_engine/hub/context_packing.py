"""Bounded serialization of agent evidence. Relation indexes are response-local."""

from __future__ import annotations

import json
from collections import defaultdict


def _size(obj: object) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _pack(out: dict, items: list[dict], links: list[dict], effects: list[dict], budget: int) -> dict:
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
