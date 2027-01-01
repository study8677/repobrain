"""Join extracted contracts within the selected scope and trace impacts."""
from __future__ import annotations

from collections import Counter, defaultdict, deque

from .context_extraction import EVENT_SCOPE_FIELDS, extract_relations

__all__ = [
    "extract_relations",
    "impact_relations",
    "link_relations",
    "scoped_links",
]


def _group_key(row: dict) -> tuple[str, str]:
    key = row["key"]
    if row["kind"] == "rpc":
        key = key.rsplit(".", 1)[-1]
    return row["kind"], key


def _scope(row: dict) -> tuple[str | None, ...]:
    if row["kind"] == "event":
        return tuple(row.get(field) for field in EVENT_SCOPE_FIELDS)
    return (row.get("scope"),)


def _same_domain(source: dict, target: dict) -> bool:
    # Missing or dynamic fields cannot contradict a known value.
    fields = EVENT_SCOPE_FIELDS if source["kind"] == "event" else ("scope",)
    for field in fields:
        if source.get(field) and target.get(field) and source[field] != target[field]:
            return False
    if source["kind"] == "rpc" and "." in source["key"] and "." in target["key"]:
        return source["key"] == target["key"]
    return True


def _link(records: list[dict], i: int, j: int, count: int) -> dict:
    source, target = records[i], records[j]
    kind = source["kind"]
    qualified = (
        kind == "rpc" and "." in source["key"] and source["key"] == target["key"]
    )
    scope = _scope(source)
    if count > 1:
        confidence = "ambiguous"
        reason = f"{count} possible targets for this {kind} contract"
    elif qualified or (any(scope) and "" not in scope and scope == _scope(target)):
        confidence = "matched"
        reason = "Matching static contract and scope"
    else:
        confidence = "candidate"
        reason = {
            "http": "Same method and path; service routing unverified",
            "rpc": "Same service and method; RPC package unverified",
            "event": "Same topic; broker and payload schema unverified",
        }[kind]
    if target.get("declaration"):
        reason += " (declaration only)"
    return {
        "source": i,
        "target": j,
        "kind": kind,
        "key": target["key"],
        "confidence": confidence,
        "reason": reason,
    }


def scoped_links(
    records: list[dict], seeds: list[int], *, max_hops: int = 2, limit: int = 512
) -> tuple[list[dict], bool]:
    """Follow only reachable contracts. Keep indices relative to the original input.

    The bound applies to emitted links, never to the ambiguity test. For a query
    starting at a subscriber, count all compatible destinations of each publisher,
    including subscribers outside the current frontier.
    """
    if max_hops < 0 or limit < 0 or any(not 0 <= i < len(records) for i in seeds):
        raise ValueError("Invalid relation seed, hop limit or result limit")
    if not seeds or not max_hops:
        return [], False

    clients = defaultdict(list)
    targets = defaultdict(list)
    owners = defaultdict(list)
    for i, row in enumerate(records):
        side = clients if row["role"] in {"client", "publisher"} else targets
        side[_group_key(row)].append(i)
        owner = row.get("owner") or row.get("symbol")
        if owner:
            owners[row["repo"], row["path"], owner].append(i)

    # Reuse cardinality across all call sites of one contract. Same-file
    # matches are excluded individually without rescanning the target bucket.
    counts = {}
    visited = set()
    edges = {}
    frontier = dict.fromkeys(seeds)
    for _ in range(max_hops):
        if not frontier:
            break
        group = frontier.copy()
        for i in frontier:
            row = records[i]
            owner = row.get("owner") or row.get("symbol")
            if owner:
                group.update(
                    dict.fromkeys(owners.pop((row["repo"], row["path"], owner), ()))
                )
        frontier = {}
        visited.update(group)
        for current in group:
            row = records[current]
            forward = row["role"] in {"client", "publisher"}
            bucket = _group_key(row)
            for other in (targets if forward else clients)[bucket]:
                i, j = (current, other) if forward else (other, current)
                if (i, j) in edges:
                    continue
                source, target = records[i], records[j]
                location = source["repo"], source["path"]
                if location == (target["repo"], target["path"]) or not _same_domain(
                    source, target
                ):
                    continue
                if len(edges) >= limit:
                    return list(edges.values()), True
                signature = source["kind"], source["key"], _scope(source)
                if signature not in counts:
                    files = Counter(
                        (records[k]["repo"], records[k]["path"])
                        for k in targets[bucket]
                        if _same_domain(source, records[k])
                    )
                    counts[signature] = sum(files.values()), files
                total, files = counts[signature]
                edges[i, j] = _link(records, i, j, total - files[location])
                if other not in visited:
                    frontier[other] = None
    return list(edges.values()), False


def link_relations(records: list[dict]) -> list[dict]:
    """Return the full join when explicitly requested, preserving input order."""
    sources = [
        i for i, row in enumerate(records) if row["role"] in {"client", "publisher"}
    ]
    links, _ = scoped_links(records, sources, max_hops=1, limit=len(records) ** 2)
    return links


def impact_relations(
    records: list[dict], links: list[dict], seeds: list[int], *, max_hops: int = 2
) -> list[dict]:
    """Trace contract consumers. A handler's own output may carry an impact onward."""
    if max_hops < 0 or any(not 0 <= s < len(records) for s in seeds):
        raise ValueError("Invalid impact seed or hop limit")
    owners = defaultdict(list)
    outgoing = defaultdict(list)
    for i, row in enumerate(records):
        owner = row.get("owner") or row.get("symbol")
        if owner:
            owners[row["repo"], row["path"], owner].append(i)
    for link in links:
        src, dst = link["source"], link["target"]
        if link["kind"] != "event":
            src, dst = dst, src
        outgoing[src].append((dst, link))
    queue = deque((i, 0, "matched") for i in seeds)
    # A literal topic can select *both* endpoints. Its direct consumers are
    # still impacts, even though those seeds must not be enqueued a second time.
    initial = set(seeds)
    scheduled = initial.copy()
    reported = set()
    results = []
    levels = ["matched", "candidate", "ambiguous"]
    while queue:
        i, hops, prior = queue.popleft()
        if hops >= max_hops:
            continue
        row = records[i]
        owner = row.get("owner") or row.get("symbol")
        # FIFO visits every owner at its shallowest reachable depth. Avoid
        # traversing the same handler once per matching contract in that body.
        peers = owners.pop((row["repo"], row["path"], owner), ()) if owner else [i]
        for peer in peers:
            for dst, edge in outgoing[peer]:
                if dst in reported or (hops > 0 and dst in scheduled):
                    continue
                reported.add(dst)
                confidence = max((prior, edge["confidence"]), key=levels.index)
                if peer != i and peer not in initial and confidence == "matched":
                    confidence = "candidate"
                results.append(
                    {
                        "index": dst,
                        "hops": hops + 1,
                        "via": peer,
                        "confidence": confidence,
                        "reason": edge["reason"],
                    }
                )
                if dst not in scheduled:
                    scheduled.add(dst)
                    queue.append((dst, hops + 1, confidence))
    return results
