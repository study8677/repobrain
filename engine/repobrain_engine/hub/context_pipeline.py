"""Bounded, model-free project evidence for an external coding agent."""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ._utils import redact_secrets
from .context_index import Checkout, load_checkout
from .context_relations import scoped_links, impact_relations
from .project_scope import resolve_scope

_LOCATION = tuple[str, str, int]
_DEFINITION = re.compile(
    r"\b(def|function|class|func|interface|type|struct|enum|const|export)\s+"
)
_STOP = set(
    "the and for from with this what where how does call called which find why are used that into".split()
)


class _InvalidMember(ValueError):
    def __init__(self, name: str, reason: str):
        super().__init__(reason)
        self.name = name


def _terms(task: str, anchors: list[str]) -> list[str]:
    terms = [s.strip() for s in anchors]
    if not terms:
        terms = [
            s
            for s in re.findall(r"[a-zA-Z_][a-zA-Z_0-9]{2,}|[\u3400-\u9fff]{2,}", task)
            if s.lower() not in _STOP
        ]
    if len(terms) > 32 or any(
        not s or len(s) > 256 or any(c in s for c in "\n\r\0") for s in terms
    ):
        raise ValueError(
            "Use at most 32 nonempty single-line anchors of up to 256 characters."
        )
    return list(dict.fromkeys(terms))


def _file_keys(files: list[str], scope: dict[str, Path]) -> set[tuple[str, str]]:
    selected = set()
    for value in files:
        if ":" in value:
            repo, path = value.split(":", 1)
        elif len(scope) == 1:
            repo, path = next(iter(scope)), value
        else:
            raise ValueError("Qualify --file with repo:path for a project.")
        if repo not in scope:
            raise ValueError(f"Unknown repository for --file: {repo}")
        while path.startswith("./"):
            path = path[2:]
        selected.add((repo, path))
    return selected


def _literal_hits(
    checkouts: dict[str, Checkout], terms: list[str], files: set[tuple[str, str]]
) -> list[tuple[int, _LOCATION]]:
    hits = []
    frequencies = Counter()
    # Regex alternatives match left to right. A shorter prefix would make
    # an exact identifier look like a partial match and lower its score.
    longest_first = sorted(terms, key=len, reverse=True)
    needle = re.compile("|".join(map(re.escape, longest_first)), re.I) if terms else None
    for name, repo in checkouts.items():
        for alias, path in files:
            if alias == name:
                lines = repo.lines(path)
                if lines and not terms:
                    hits.append((100, (name, path, 1)))
        if needle is None:
            continue
        for path, lines in repo.matches.items():
            if files and (name, path) not in files:
                continue
            for line, text in enumerate(lines, 1):
                found = needle.search(text)
                if not found:
                    continue
                before = text[: found.start()]
                score = 10
                if _DEFINITION.search(before) or re.match(
                    r"\s*(?:raise |except |@)", text
                ):
                    score += 35
                if text[found.end() :].lstrip().startswith(("(", "=", ":")):
                    score += 15
                if text.strip().startswith(("#", "//", "import ", "from ")):
                    score -= 8
                if "test" in path.lower() or path.endswith(".md"):
                    score -= 10
                if re.fullmatch(r"[A-Za-z_]\w*", found.group()):
                    if (before and (before[-1].isalnum() or before[-1] == "_")) or (
                        found.end() < len(text) and re.match(r"\w", text[found.end()])
                    ):
                        score -= 25
                # Prefer source diversity over repeated matches in a single file.
                key = (name, path, found.group().casefold(), score)
                hits.append((score - min(12, frequencies[key]), (name, path, line)))
                frequencies[key] += 1
    return sorted(hits, key=lambda hit: (-hit[0], hit[1]))


def _trace(
    records: list[dict], seeds: list[int], impact: bool
) -> tuple[list[int], list[dict], list[dict], bool]:
    """Walk at most two contract boundaries, joining only the same enclosing handler."""
    if not seeds:
        return [], [], [], False
    links, limited = scoped_links(records, seeds)
    effects = impact_relations(records, links, seeds) if impact else []
    # scoped_links already enforces hop and cardinality limits. Preserve every
    # caller/callee pair, and the other contracts of the same handler.
    reached = dict.fromkeys(seeds)
    for edge in links:
        reached[edge["source"]] = reached[edge["target"]] = None

    def owner(i: int) -> tuple:
        row = records[i]
        return row["repo"], row["path"], row.get("owner") or row.get("symbol")

    owners = {owner(i) for i in reached if owner(i)[2]}
    for i in range(len(records)):
        if owner(i) in owners:
            reached[i] = None
    return list(reached), links, effects, limited


def _item(repo: Checkout, path: str, start: int, end: int, kind: str) -> dict:
    lines = repo.lines(path)
    end = min(end, len(lines))
    if not 1 <= start <= end:
        raise ValueError(
            "Invalid evidence line range. Query the current checkout again."
        )
    return dict(
        repo=repo.name,
        path=path,
        lines=[start, end],
        kind=kind,
        ref=repo.reference(path, start, end),
        text=redact_secrets("\n".join(lines[start - 1 : end])),
    )


def _expand(checkouts: dict[str, Checkout], refs: list[str]) -> list[dict]:
    result = []
    for ref in dict.fromkeys(refs):
        try:
            name, path, lo, hi, _ = ref.split(":")
            start, end = int(lo), int(hi)
            repo = checkouts[name]
        except (ValueError, KeyError) as exc:
            raise ValueError("Invalid or out-of-scope evidence reference.") from exc
        if ref != repo.reference(path, start, end):
            raise ValueError("Stale evidence reference. Rerun the context query.")
        result.append(_item(repo, path, max(1, start - 8), end + 12, "expanded"))
    return result


def _size(obj: object) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _pack(
    out: dict, items: list[dict], links: list[dict], effects: list[dict], budget: int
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
        cost = _size(item) + 1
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
            cost = _size(mapped) + 1
            if used + cost <= budget:
                out[field].append(mapped)
                out["omitted_" + field] -= 1
                used += cost
    return out


def _collect(
    checkouts: dict[str, Checkout],
    terms: list[str],
    files: set[tuple[str, str]],
    impact: bool,
    budget: int,
):
    hits = _literal_hits(checkouts, terms, files)
    positions = {loc for _, loc in hits}
    records = [r for repo in checkouts.values() for r in repo.records]
    needles = {s.casefold() for s in terms}
    seeds = []
    for i, row in enumerate(records):
        source = row["repo"], row["path"]
        if files and source not in files:
            continue
        if (
            not terms
            or row.get("symbol", "").casefold() in needles
            or row["key"].casefold() in needles
            or (*source, row["line"]) in positions
        ):
            seeds.append(i)
    reached, links, effects, limited = _trace(records, seeds, impact)
    # Keep seed and directly related contracts ahead of broad lexical matches.
    ordered = list(dict.fromkeys(seeds + [e["index"] for e in effects] + reached))
    indices = {idx: n for n, idx in enumerate(ordered)}
    items = []
    covered = set()
    linked = {e[k] for e in links for k in ("source", "target")}
    for idx in ordered:
        r = records[idx]
        repo, path, line = r["repo"], r["path"], r["line"]
        try:
            checkouts[repo].verify_contracts(path)
        except (ValueError, OSError) as exc:
            raise _InvalidMember(repo, str(exc)) from exc
        start = r.get("owner", line)
        start = start if line - 2 <= start < line else line
        end = min(line + 6, max(r["end"] + 1, line + 1))
        item = _item(checkouts[repo], path, start, end, r["role"])
        item["contract"] = r["key"]
        if idx not in linked:
            item["gap"] = "No matching counterpart verified in selected scope"
        if r.get("symbol"):
            item["symbol"] = r["symbol"]
        items.append(item)
        covered.update((repo, path, n) for n in range(start, end + 1))
    for edge in links:
        for k in ("source", "target"):
            edge[k] = indices[edge[k]]
    for effect in effects:
        for k in ("index", "via"):
            effect[k] = indices[effect[k]]
    # Avoid spending all of the evidence budget on adjacent matches in one file.
    count = len(items)
    for _, (repo, path, line) in hits:
        if (repo, path, line) in covered:
            continue
        count += 1
        # Each record needs more than 80 characters even with an empty snippet.
        # Skip hashing and redaction of the long tail for very common anchors.
        if len(items) < budget // 80:
            items.append(_item(checkouts[repo], path, line, line + 2, "source"))
        covered.update((repo, path, n) for n in range(line, line + 3))
    return items, links, effects, count, limited


def query_context(
    workspace: Path | list[Path],
    *,
    task: str = "",
    anchors: list[str] | None = None,
    files: list[str] | None = None,
    project: str | None = None,
    repos: list[str] | None = None,
    expand: list[str] | None = None,
    impact: bool = False,
    budget: int = 6000,
    discover: bool = True,
) -> dict:
    """Locate current code across scoped Git checkouts without running an LLM."""
    if not 512 <= budget <= 100000:
        raise ValueError("Budget must be between 512 and 100000 JSON characters.")
    if expand and (task or anchors or files or impact):
        raise ValueError("Use --expand separately from query terms and --impact.")
    terms = _terms(task, anchors or [])
    if not terms and not expand and not files:
        if task.strip():
            raise ValueError(
                "Task text produced no searchable terms. Retry with --anchor SYMBOL "
                "(or MCP anchors) for an exact identifier, or supply a file."
            )
        raise ValueError(
            "Supply a code anchor, file, searchable task or evidence reference."
        )
    scope = resolve_scope(workspace, project, repos, discover=discover)
    selected = _file_keys(files or [], scope)
    checkouts, states = {}, []
    with ThreadPoolExecutor(max_workers=min(len(scope), 4)) as pool:
        jobs = {
            name: pool.submit(load_checkout, name, root, terms, expanding=bool(expand))
            for name, root in scope.items()
        }
        for name, job in jobs.items():
            try:
                checkouts[name] = job.result()
            except (
                OSError,
                RuntimeError,
                ValueError,
                subprocess.SubprocessError,
            ) as exc:
                states.append(
                    dict(id=name, state="unavailable", error=redact_secrets(str(exc)))
                )
    limited = False
    if expand:
        items, links, effects = _expand(checkouts, expand), [], []
        count = len(items)
    else:
        # Rebuild links without a damaged member so that no stale edge survives.
        while True:
            try:
                items, links, effects, count, limited = _collect(
                    checkouts, terms, selected, impact, budget
                )
                break
            except _InvalidMember as exc:
                del checkouts[exc.name]
                states.append(
                    dict(id=exc.name, state="unavailable", error=redact_secrets(exc))
                )
    for repo in checkouts.values():
        repo.verify()
        states.append(repo.metadata())
    out = dict(
        schema="context.v1",
        partial=len(checkouts) != len(scope),
        repos=sorted(states, key=lambda row: row["id"]),
        matches=count,
        link_limit_reached=limited,
    )
    return _pack(out, items, links, effects, budget)
