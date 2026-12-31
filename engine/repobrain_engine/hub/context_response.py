"""Bounded context.v2 responses and stateless, snapshot-bound continuations."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .context_evidence import EvidenceSet
from .context_index import Checkout, read_source
from .context_knowledge import living_knowledge_fingerprint_parts
from .context_packing import MAX_BUDGET, _size, pack_policy, pack_reminders
from .fact_extraction import is_test_source

_OVERSIZED = "Evidence that no page can hold was left out. Read those files directly."


@dataclass(frozen=True)
class Page:
    fingerprint: str
    kind: str = "evidence"
    depth: int = 2
    start: int = 0
    is_continuation: bool = False
    # A later unit may be the only one that fits alongside first-page policy.
    served: int | None = None

    def token(self, kind: str, start: int, *, depth: int | None = None) -> str:
        key = f"{kind}.{depth or self.depth}.{start}"
        if kind == "evidence" and self.served is not None:
            key += f".{self.served}"
        checksum = hashlib.sha256(f"{self.fingerprint}/{key}".encode()).hexdigest()[:24]
        return f"{key}.{checksum}"

    @classmethod
    def for_query(
        cls,
        scope: dict[str, Path],
        checkouts: dict[str, Checkout],
        args: tuple,
        cursor: str | None,
        *,
        living_roots: Sequence[Path] = (),
    ) -> Page:
        """Bind a cursor to the original scope, source versions and selection."""
        digest = hashlib.sha256(json.dumps(args, ensure_ascii=False).encode())
        for name, root in scope.items():
            repo = checkouts.get(name)
            identity = (
                name,
                str(root),
                repo.head if repo else None,
                repo.snapshot.get("head_sha") if repo else None,
                repo.snapshot.get("facts_digest") if repo else None,
            )
            digest.update(json.dumps(identity).encode())
            if repo and repo.dirty:
                for path in sorted(repo.changed):
                    text = read_source(root, path)
                    digest.update(json.dumps((path, text), ensure_ascii=False).encode())
        lk_parts = living_knowledge_fingerprint_parts(living_roots)
        if lk_parts:
            digest.update(json.dumps(lk_parts, ensure_ascii=False).encode())
        fingerprint = digest.hexdigest()
        if not cursor:
            return cls(fingerprint)
        match = re.fullmatch(r"(repos|evidence|depth)\.([1-8])\.(\d{1,10})(?:\.(\d{1,10}))?\.[a-f0-9]{24}", cursor)
        if match:
            served = int(match[4]) if match[4] else None
            page = cls(fingerprint, match[1], int(match[2]), int(match[3]), is_continuation=True, served=served)
            if page.token(page.kind, page.start) == cursor:
                return page
        raise ValueError("Stale or mismatched continuation. Rerun the original query.")


def _coverage(states: list[dict], depth: int, more: bool, capped: bool) -> tuple[dict, list[str]]:
    missing = [r["id"] for r in states if r["state"] == "unavailable"]
    analysis = Counter(r["analysis"] for r in states if "analysis" in r)
    skipped = sum(row.get("skipped", 0) for row in states)
    rejected = sum(row.get("rejected_claims", 0) for row in states)
    coverage = {
        "selected": len(states),
        "inspected": len(states) - len(missing),
        "analysis": dict(analysis),
        "skipped": skipped,
        "rejected_claims": rejected,
        "depth": depth,
        "depth_limited": more,
        "omitted_repos": len(states),
    }
    gaps = []
    if missing:
        gaps.append("Unavailable repositories: " + ", ".join(missing))
    if analysis["stale"]:
        gaps.append("Changed inputs: stale model claims excluded.")
    if analysis["invalid"] or rejected:
        gaps.append("Invalid model analysis or unsupported claims excluded.")
    if any(analysis[k] for k in ("absent", "static", "legacy")):
        gaps.append("Some repositories have no structured AI analysis.")
    if skipped:
        gaps.append("Some source files were skipped.")
    if capped:
        gaps.append("Edge limit reached. Narrow the scope or query.")
    if more:
        gaps.append("Traversal depth reached. More relationships may exist.")
    return coverage, gaps


def _order_claims(items: list[dict], links: list[dict], claims: list[dict]) -> list[dict]:
    """Put evidence-backed endpoints before lexical decoys. Share space across handlers."""

    def location(index):
        item = items[index]
        return item["repo"], item["path"], item.get("symbol")

    endpoints = {location(e[key]) for e in links for key in ("source", "target")}
    seen = Counter()

    def priority(claim):
        key = location(claim["index"])
        position = seen[key]
        seen[key] += 1
        return key not in endpoints, position

    return sorted(claims, key=priority)


def _units(items, links, effects, claims):
    """Offer complete relationships first, followed by claims and independent snippets."""
    attached = set()
    for field, rows, keys in (
        ("links", links, ("source", "target")),
        ("impact", effects, ("via", "index")),
        ("", ({"index": i} for i, item in enumerate(items) if item["kind"] == "test"), ("index",)),
        ("claims", _order_claims(items, links, claims), ("index",)),
    ):
        for row in rows:
            attached.update(row[key] for key in keys)
            yield field, row, keys
    for index in range(len(items)):
        if index not in attached:
            yield "", {"index": index}, ("index",)


def _checks(out: dict) -> list[dict]:
    """List only actionable locations present in this packet."""
    candidates = {i for edge in out["links"] for i in (edge["source"], edge["target"])}
    candidates.update(x["index"] for x in out["impact"])
    candidates.update(c["index"] for c in out["claims"])
    candidates.update(i for i, item in enumerate(out["evidence"]) if item["kind"] == "test")
    result, seen = [], set()
    for i in sorted(candidates):
        row = out["evidence"][i]
        key = row["repo"], row["path"], row.get("symbol")
        if key in seen or "gap" in row:
            continue
        seen.add(key)
        test = is_test_source(row["path"], row.get("symbol", ""))
        reason = (
            "test_location" if test else "contract_endpoint" if row.get("contract") else "model_claim"
        )
        result.append({"index": i, "kind": "test" if test else "inspect", "reason": reason})
    return result


def _details(out: dict, page: Page, states: list[dict], budget: int) -> dict:
    """Member details always start with the full, sorted scope, including cited members."""
    if page.start >= len(states):
        raise ValueError("Invalid member continuation.")
    out["continuations"] = {}
    out["page"] = "repos"
    for i in range(page.start, len(states)):
        out["continuations"]["repos"] = page.token("repos", i + 1)
        out["repos"].append(states[i])
        if _size(out) > budget:
            out["repos"].pop()
            if not out["repos"]:
                raise ValueError("Budget too small for repository details. Increase --budget.")
            out["continuations"]["repos"] = page.token("repos", i)
            break
    else:
        out["continuations"].clear()
    out["coverage"]["omitted_repos"] -= len(out["repos"])
    return out


def _freshness_limitation(living: dict[str, Any]) -> str | None:
    warnings = living.get("warnings") or []
    if not warnings:
        return None
    has_drifted = any("[NEEDS_REVIEW]" in w for w in warnings)
    has_expired = any("[EXPIRED]" in w for w in warnings)
    if has_drifted and has_expired:
        return (
            "Living knowledge contains drifted (needs_review) and expired items; "
            "verify before relying on them."
        )
    if has_drifted:
        return (
            "Living knowledge contains drifted (needs_review) items whose source anchors changed; "
            "verify before relying on them."
        )
    if has_expired:
        return "Living knowledge contains expired items; do not treat them as active."
    return "Living knowledge reported freshness warnings."


def pack_task(
    states: list[dict],
    result: EvidenceSet,
    *,
    budget: int,
    page: Page,
    living_knowledge: dict[str, Any] | None = None,
) -> dict:
    """Commit rows only if their evidence, member revisions and diagnostics all fit."""
    items, links, effects, claims = result.items, result.links, result.effects, result.claims
    count, capped, deeper = len(result), result.edge_limit, result.more_depth
    coverage, gaps = _coverage(states, page.depth, deeper, capped)
    coverage["test_locations"] = sum(
        item["kind"] == "test" or is_test_source(item["path"], item.get("symbol", "")) for item in items
    )
    include_living = (
        living_knowledge is not None
        and page.kind != "repos"
        and not (page.kind == "evidence" and page.is_continuation)
    )
    if include_living:
        freshness_gap = _freshness_limitation(living_knowledge)
        if freshness_gap:
            gaps.append(freshness_gap)
    out = {
        "schema": "context.v2",
        "partial": coverage["inspected"] != len(states),
        "coverage": coverage,
        "repos": [],
        "matches": count,
        "link_limit_reached": capped,
        "evidence": [],
        "links": [],
        "impact": [],
        "claims": [],
        "checks": [],
        "limitations": gaps,
        "omitted": count,
        "omitted_links": len(links),
        "omitted_impact": len(effects),
        "omitted_claims": len(claims),
        "continuations": {},
    }
    if page.kind == "repos":
        return _details(out, page, states, budget)
    by_name = {r["id"]: r for r in states}
    required = [
        row
        for row in states
        if (
            row["state"] == "unavailable"
            or row.get("dirty")
            or row.get("skipped")
            or row.get("analysis") in {"invalid", "stale"}
            or row.get("rejected_claims")
        )
    ]
    visible = {r["id"] for r in required}
    out["repos"].extend(required)
    cursors = out["continuations"]
    if deeper and page.depth < 8:
        cursors["depth"] = page.token("depth", 0, depth=min(8, page.depth + 2))
    if len(required) < len(states):
        cursors["repos"] = page.token("repos", 0)
    if _size(out) > budget:
        raise ValueError("Budget too small for repository diagnostics. Increase --budget.")

    index_map = {}
    units = list(_units(items, links, effects, claims))
    length = len(units) + len(result.tail)
    if length:
        cursors["evidence"] = page.token("evidence", length)
        gaps.append("Evidence page is incomplete. Use the continuation or increase --budget.")
    if include_living:
        out = pack_policy(out, living_knowledge, budget)
    for offset in range(page.start, length):
        if offset == page.served:
            continue
        if offset < len(units):
            field, row, keys = units[offset]
        else:
            field, row, keys = "", {"index": len(items) + offset - len(units)}, ("index",)
        first = include_living and not index_map
        positions = list(dict.fromkeys(row[key] for key in keys if row[key] not in index_map))
        extras = []
        for pos in positions:
            item = result.row(pos)
            index_map[pos] = len(out["evidence"])
            out["evidence"].append(item)
            name = item["repo"]
            if name not in visible:
                visible.add(name)
                extras.append(name)
                out["repos"].append(by_name[name])
        if field:
            out[field].append({**row, **{key: index_map[row[key]] for key in keys}})
        # Measure the first candidate as actually serialized. In particular a
        # sole unit needs neither an incomplete notice nor a continuation.
        if first:
            trial = dict(cursors)
            if len(visible) == len(states):
                trial.pop("repos", None)
            if offset != page.start:
                trial["evidence"] = replace(page, served=offset).token("evidence", page.start)
            elif offset + 1 == length:
                trial.pop("evidence")
            size = _size({
                **out, "continuations": trial,
                "limitations": gaps if "evidence" in trial else gaps[:-1],
            })
        else:
            size = _size(out)
        if size > budget:
            if field:
                out[field].pop()
            for pos in positions:
                out["evidence"].pop()
                del index_map[pos]
            for name in extras:
                visible.remove(name)
                out["repos"].pop()
            if not out["evidence"]:
                if include_living:
                    # Try the next complete unit. The cursor remembers the
                    # winner so deferred units remain reachable exactly once.
                    if offset + 1 < length:
                        continue
                    cursors["evidence"] = page.token("evidence", page.start)
                    gaps[-1] = "No complete evidence fits with policy. Use the continuation."
                    break
                # The next page starts without the notice, so judge the row without it.
                noted = _OVERSIZED in gaps
                fresh = size - (_size(_OVERSIZED) + 1 if noted else 0)
                if fresh <= budget:
                    cursors["evidence"] = page.token("evidence", offset)
                    break
                # A larger budget cannot help here, and a cursor would stop at the same row.
                if fresh > MAX_BUDGET:
                    if not noted:
                        gaps.insert(0, _OVERSIZED)
                    if _size(out) <= budget:
                        continue
                raise ValueError(
                    "Budget too small for the next complete evidence row. Increase --budget."
                )
            cursors["evidence"] = page.token("evidence", offset)
            break
        # The first unit now includes every endpoint, remapped edge and
        # required member. Only the remaining space may be spent on prose.
        if first:
            cursors.clear()
            cursors.update(trial)
            if "evidence" not in cursors:
                gaps.pop()
            pack_reminders(out, living_knowledge, budget)
            if offset != page.start:
                break
        # Reserve relevant checks before optional prose can exhaust the page.
        if positions and (field or out["evidence"][-1]["kind"] == "test"):
            checks = _checks(out)
            if _size({**out, "checks": checks}) <= budget:
                out["checks"] = checks
    else:
        if cursors.pop("evidence", None) is not None:
            gaps.pop()

    if include_living and not out["evidence"]:
        pack_reminders(out, living_knowledge, budget)
    out["omitted"] -= len(out["evidence"])
    for field in ("links", "impact", "claims"):
        out[f"omitted_{field}"] -= len(out[field])
    checks = _checks(out)
    if _size({**out, "checks": checks}) <= budget:
        out["checks"] = checks
    if len(visible) < len(states):
        all_repos = {
            **out,
            "repos": states,
            "continuations": {k: v for k, v in cursors.items() if k != "repos"},
        }
        if _size(all_repos) <= budget:
            out = all_repos
    if len(out["repos"]) == len(states):
        out["continuations"].pop("repos", None)
    out["repos"].sort(key=lambda r: r["id"])
    coverage["omitted_repos"] -= len(out["repos"])
    if _size(out) > budget:
        raise ValueError("Budget too small for response. Increase --budget.")
    return out
