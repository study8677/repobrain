"""Bounded, model-free project evidence for an external coding agent."""

from __future__ import annotations

import re
import subprocess
from bisect import bisect_right
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise
from pathlib import Path

from ._source_paths import is_test_path
from ._utils import redact_secrets
from .context_evidence import EvidenceSet, source_item
from .context_index import Checkout, load_checkout
from .context_knowledge import (
    Match,
    add_claims,
    add_test_locations,
    collect_living_knowledge,
    rank_claims,
)
from .context_packing import MAX_BUDGET, _pack, _size
from .context_relations import impact_relations, scoped_links
from .context_response import Page, pack_task
from .project_scope import resolve_scope

__all__ = ["_size", "query_context"]

MIN_BUDGET = 512

_LOCATION = tuple[str, str, int]
# Each pattern captures a name that a line declares. They are lookaheads, so that
# "export function name" is also read from "function".
_DECLARED_NAME = tuple(
    map(
        re.compile,
        (
            (r"\b(?=(?:def|function|class|func|interface|type|struct|enum|const|export)"
            r"\s+(\w*))"),
            r"\b(?=function\s*\*\s*(\w*))",
            # Go method receiver: func (s *Store) name
            r"\b(?=func\s*\([^()]*\)\s*(\w*))",
            # const int name, export let name
            r"\b(?=(?:const|export)\s+(?!default\b)[\w<>]+(?:::[\w<>]+)*[\s*&]+(\w*))",
            # def self.name, class Outer::Name
            (r"\b(?=(?:def|class|struct|enum)\s+@{0,2}\w+(?:(?:::|\.)\w+)*"
            r"(?:::|\.)(\w+))"),
            # function Module.name, function Module:name
            r"\b(?=function\s+\w+(?:[.:]\w+)*[.:](\w+))",
            # struct type *name, class EXPORT_MACRO name
            r"\b(?=(?:class|struct|enum)\s+\w+[\s*&]+(\w+))",
            # enum class [[attribute]] name, struct __attribute__((packed)) name
            (r"\b(?=(?:class|struct|enum)\s*(?:\[\[[^\]]*\]\]"
            r"|\s\w+\s*\((?:[^()]|\([^()]*\))*\))\s*(\w+))"),
        ),
    )
)
_BINDING_KEYWORD = re.compile(r"\b(?:const|export|type|enum)\b")
_BINDING_TOKEN = re.compile(
    r"""(?P<word>(?:[^\W\d]|\$)[\w$]*) | //.* | \\. | => | [=!<>]=+ | [{}()\[\],;:=<>]
      | "(?:[^"\\]|\\.)*" | '(?:[^'\\]|\\.)*' | `(?:[^`\\]|\\.)*`""",
    re.VERBOSE,
)
_STOP = {
    "the", "and", "for", "from", "with", "this", "what", "where", "how", "does",
    "call", "called", "which", "find", "why", "are", "used", "that", "into",
}
_WORD_BREAK = re.compile(r"[\W_]+|(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
# Letters of any script form task words (accented Latin, Cyrillic, Greek,
# kana, Hangul). CJK runs stay separate terms of two or more characters.
_TASK_TERM = re.compile(r"[^\W\d\u3400-\u9fff][^\W\u3400-\u9fff]{2,}|[\u3400-\u9fff]{2,}")


def _words(value: str) -> list[str]:
    """Split before lowering case so HTTPClient and http_client agree.

    lower(), not casefold(): git grep -i and re.IGNORECASE use simple case
    mappings, and casefold() would turn a German sharp s into "ss", which they miss.
    """
    return [word.lower() for word in _WORD_BREAK.split(value) if word]


def _task_words(terms: list[str]) -> list[str]:
    words = dict.fromkeys(
        word for term in terms if term.casefold() not in {"fix", "update", "implement"}
        for word in _words(term) if len(word) >= 2 and word not in _STOP
    )
    return list(words)[:32]


class _InvalidMember(ValueError):
    def __init__(self, name: str, reason: str):
        super().__init__(reason)
        self.name = name


def _terms(task: str, anchors: list[str], *, bounded_task: bool = False) -> list[str]:
    terms = [s.strip() for s in anchors]
    if not terms:
        terms = [
            s
            for s in _TASK_TERM.findall(task)
            if s.lower() not in _STOP
        ]
        if bounded_task:
            # The full question still participates in model-knowledge ranking.
            # Keep the number of literal git grep arguments bounded.
            terms = list(dict.fromkeys(s[:256] for s in terms))[:32]
        else:
            # The anchor limit below counts a repeated word once.
            terms = list(dict.fromkeys(terms))
    if len(terms) > 32 or any(
        not s or len(s) > 256 or any(c in s for c in "\n\r\0") for s in terms
    ):
        raise ValueError(
            "Use at most 32 nonempty single-line anchors of up to 256 characters."
        )
    return list(dict.fromkeys(terms))


def _normalized_file_path(value: str) -> str:
    path = value.split(":", 1)[1] if ":" in value else value
    path = path.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:].strip()
    if not path:
        raise ValueError("File hints must name a nonempty path.")
    return path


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
        path = _normalized_file_path(value)
        selected.add((repo, path))
    return selected


def _bound_names(text: str) -> set[tuple[int, int]]:
    """Spans of the names bound by const, export let/var, export lists and enums.

    Covers later names (const a = 1, b = 2) and destructuring. One pass over the
    line: a bracket suspends the state around it, so a comma or a name inside a
    default value is never taken for a binding.
    """
    spans: set[tuple[int, int]] = set()
    suspended = []
    # kind is None outside a declaration. In a value, names are only used.
    kind, in_value = None, False
    words: list[tuple[int, int]] = []
    keyed = typed = False
    angles = 0
    enum_head = False
    previous = ""

    def bind() -> None:
        # The words before "=" are a type and a name, in either order. In a
        # list, only the last one is bound: { key as name }.
        spans.update(words if kind in ("const", "let") else words[-1:])

    for token in _BINDING_TOKEN.finditer(text):
        sign = token[0]
        in_target = kind is not None and not in_value
        if token["word"]:
            enum_head = enum_head or sign == "enum"
            if (sign == "const" and previous != "as") or (
                sign in ("let", "var") and previous == "export"
            ):
                kind, in_value = "const" if sign == "const" else "let", False
                words, keyed, typed, angles = [], False, False, 0
            elif in_target:
                words.append(token.span())
        elif sign in ("{", "[", "("):
            opened = None
            if sign == "{" and enum_head:
                opened = "enum"
            elif in_target:
                computed_key = sign == "[" and kind == "{" and not keyed
                # C++: const auto [a, b] = pair
                unpacked = sign == "[" and previous in ("auto", "&")
                if kind == "enum":
                    # Name(payload), Name { payload } or [Attribute] Name
                    bind()
                elif not computed_key:
                    if sign != "(" and (not words or unpacked):
                        opened = sign
                    in_value = True
                words = []
            elif sign == "{" and previous in ("export", "type"):
                opened = sign
            suspended.append((kind, in_value, keyed, typed, angles))
            kind, in_value, enum_head = opened, False, False
            words, keyed, typed, angles = [], False, False, 0
        elif sign in ("}", "]", ")"):
            if in_target and kind in ("{", "[", "enum"):
                bind()
            kind, in_value, keyed, typed, angles = (
                suspended.pop() if suspended else (None, False, False, False, 0)
            )
            words = []
        elif sign == "," and not angles:
            if in_target and kind != "const":
                bind()
            in_value, words, keyed, typed = False, [], False, False
        elif sign == ";":
            if in_target and kind == "let":
                bind()
            kind, in_value, enum_head, words = None, False, False, []
        elif sign == "=" and not angles:
            if in_target:
                bind()
            in_value, words, typed, angles = True, [], False, 0
        elif sign == ":" and in_target:
            if kind == "{" and not keyed:
                keyed = True
            else:
                bind()
                in_value = typed = True
            words = []
        elif sign == "<" and (typed or angles or previous == "="):
            angles += 1
        elif sign == ">":
            angles = max(0, angles - 1)
            words = []
        previous = sign
    if kind in ("{", "[", "enum", "let") and not in_value:
        bind()
    return spans


def _declared_names(text: str) -> list[tuple[int, int]]:
    """Sorted spans of the names that *text* declares, not those it only uses."""
    spans = {found.span(1) for name in _DECLARED_NAME for found in name.finditer(text)}
    if _BINDING_KEYWORD.search(text):
        spans |= _bound_names(text)
    return sorted(spans)


def _task_hits(
    checkouts: dict[str, Checkout], words: list[str], files: set[tuple[str, str]]
) -> list[tuple[int, _LOCATION]]:
    """Prefer joint module and symbol matches over isolated mentions."""
    wanted = set(words)
    phrases = set(pairwise(words))
    needle = re.compile("|".join(map(re.escape, words)), re.IGNORECASE)
    hits = []
    precise = set()
    for name, repo in checkouts.items():
        for path, lines in repo.matches.items():
            if files and (name, path) not in files:
                continue
            module = _words(Path(path).stem)
            module_hits = wanted.intersection(module)
            module_pairs = phrases.intersection(pairwise(module))
            secondary = is_test_path(path) or path.endswith(".md")
            definitions = {}
            calls = set()
            for line, text in enumerate(lines, 1):
                if not needle.search(text):
                    continue
                tokens = _words(text)
                local = wanted.intersection(tokens)
                if not local:
                    continue
                coverage = local | module_hits
                pairs = phrases.intersection(pairwise(tokens))
                symbols = [text[start:end] for start, end in _declared_names(text)]
                declared = set()
                for symbol in symbols:
                    declared.update(wanted.intersection(_words(symbol)))
                called = {
                    m[1]
                    for m in re.finditer(r"\b(\w+)\s*\(", text)
                    if wanted.intersection(_words(m[1]))
                }
                prose = text.lstrip().startswith(("#", "//", "import ", "from ", "raise "))
                # Count distinct words, never raw occurrences. A file name
                # alone should not promote every reference in that module.
                score = (
                    40 * len(coverage) + 10 * len(local) + 10 * len(pairs | module_pairs)
                    + 20 * len(declared) + 10 * bool(called) - 30 * secondary - 30 * prose
                )
                hit = (score, (name, path, line))
                hits.append(hit)
                if secondary or prose:
                    continue
                for symbol in symbols:
                    definitions.setdefault(symbol, []).append(hit)
                # When production definitions/calls cover the entire query,
                # stop there instead of filling the budget with weaker hits.
                if coverage == wanted and len(local) >= 2 and (declared or called):
                    precise.add(hit)
                    calls.update(called)
            # A caller can supply a word missing from the signature. Retain
            # the corresponding local definition even without a return type.
            for symbol in calls:
                precise.update(definitions.get(symbol, ()))
    return sorted(precise or hits, key=lambda hit: (-hit[0], hit[1]))


def _literal_hits(
    checkouts: dict[str, Checkout], terms: list[str], files: set[tuple[str, str]]
) -> list[tuple[int, _LOCATION]]:
    hits = []
    frequencies = Counter()
    # Regex alternatives match left to right. A shorter prefix would make
    # an exact identifier look like a partial match and lower its score.
    longest_first = sorted(terms, key=len, reverse=True)
    needle = re.compile("|".join(map(re.escape, longest_first)), re.IGNORECASE) if terms else None
    paths_by_repo: dict[str, list[str]] = {}
    for alias, path in files:
        paths_by_repo.setdefault(alias, []).append(path)
    for name, repo in checkouts.items():
        for path in paths_by_repo.get(name, ()):
            lines = repo.lines(path)
            if lines and not terms:
                hits.append((100, (name, path, 1)))
        if needle is None:
            continue
        for path, lines in repo.matches.items():
            if files and (name, path) not in files:
                continue
            penalize_path = is_test_path(path) or path.endswith(".md")
            for line, text in enumerate(lines, 1):
                # Line-wide modifiers are shared by every occurrence: rescanning
                # the prefix and re-slicing the suffix per hit was quadratic on
                # dense lines (minified bundles).
                if not needle.search(text):
                    continue
                declared = _declared_names(text)
                header = bool(re.match(r"\s*(?:raise |except |@)", text))
                demoted = text.lstrip().startswith(("#", "//", "import ", "from "))
                best: tuple[int, re.Match[str]] | None = None
                for found in needle.finditer(text):
                    # Score every occurrence: a partial identifier must not mask
                    # an exact call later on the same line.
                    score = 10
                    # The match must start in a declared name: "port" inside
                    # "export" or a call beside a declaration gets no bonus.
                    nearest = bisect_right(declared, (found.start(), len(text))) - 1
                    if header or (
                        nearest >= 0 and found.start() <= declared[nearest][1]
                    ):
                        score += 35
                    next_char = found.end()
                    while next_char < len(text) and text[next_char].isspace():
                        next_char += 1
                    if next_char < len(text) and text[next_char] in "(:=":
                        score += 15
                    if demoted:
                        score -= 8
                    if penalize_path:
                        score -= 10
                    if re.fullmatch(r"[A-Za-z_]\w*", found.group()):
                        start = found.start()
                        if (
                            start > 0
                            and (text[start - 1].isalnum() or text[start - 1] == "_")
                        ) or (
                            found.end() < len(text)
                            and (text[found.end()].isalnum() or text[found.end()] == "_")
                        ):
                            score -= 25
                    if best is None or score > best[0]:
                        best = (score, found)
                if best is None:
                    continue
                score, found = best
                # Prefer source diversity over repeated matches in a single file.
                key = (name, path, found.group().casefold(), score)
                hits.append((score - min(12, frequencies[key]), (name, path, line)))
                frequencies[key] += 1
    return sorted(hits, key=lambda hit: (-hit[0], hit[1]))


def _trace(
    records: list[dict], seeds: list[int], impact: bool, *, page: Page | None,
) -> tuple[list[int], list[dict], list[dict], bool, bool]:
    """Keep v1 traversal stable. Probe one extra hop for v2 continuations."""
    if not seeds:
        return [], [], [], False, False
    depth = page.depth if page else 2
    links, limited = scoped_links(records, seeds, max_hops=depth)
    deeper = False
    if page and links and not limited:
        extended, capped = scoped_links(records, seeds, max_hops=depth + 1)
        deeper = capped or len(extended) > len(links)
    effects = impact_relations(records, links, seeds, max_hops=depth) if impact else []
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
    return list(reached), links, effects, limited, deeper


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
        result.append(source_item(repo, path, max(1, start - 8), end + 12, "expanded"))
    return result


def _collect(
    checkouts: dict[str, Checkout],
    terms: list[str],
    files: set[tuple[str, str]],
    impact: bool,
    *,
    page: Page | None,
    matches: list[Match],
    words: list[str],
) -> EvidenceSet:
    hits = (
        _task_hits(checkouts, words, files) if len(words) > 1
        else _literal_hits(checkouts, terms, files)
    )
    positions = {loc for _, loc in hits}
    records = [r for repo in checkouts.values() for r in repo.records]
    needles = {s.casefold() for s in terms}
    claim_seeds = {
        (m.repo, m.file, m.claim.symbol) for m in matches
    }
    seeds = []
    for i, row in enumerate(records):
        source = row["repo"], row["path"]
        if files and source not in files:
            continue
        if (
            not terms
            or (*source, row.get("symbol")) in claim_seeds
            or row.get("symbol", "").casefold() in needles
            or row["key"].casefold() in needles
            or (*source, row["line"]) in positions
        ):
            seeds.append(i)
    reached, links, effects, limited, deeper = _trace(records, seeds, impact, page=page)
    # Keep seed and directly related contracts ahead of broad lexical matches.
    ordered = list(dict.fromkeys(seeds + [e["index"] for e in effects] + reached))
    indices = {idx: n for n, idx in enumerate(ordered)}
    result = EvidenceSet(links=links, effects=effects, edge_limit=limited, more_depth=deeper)
    items = result.items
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
        item = source_item(checkouts[repo], path, start, end, r["role"])
        item["contract"] = r["key"]
        if page and r.get("scope"):
            item["scope"] = r["scope"]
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
    if matches:
        result.claims = add_claims(checkouts, matches, items, covered)
        add_test_locations(checkouts, items)
    if words:
        # Overlap and duplicate checks are file-local. Process each file in
        # rank order, then emit in global order without pinning every match.
        by_file: dict[tuple[str, str], list[int]] = {}
        for _, (repo, path, line) in hits:
            by_file.setdefault((repo, path), []).append(line)
        selected = set()
        for (repo, path), numbers in by_file.items():
            lines = checkouts[repo].matches[path]
            seen = set()
            for line in numbers:
                span = [(repo, path, n) for n in range(line, line + 3)]
                if any(position in covered for position in span):
                    continue
                snippet = tuple(lines[line - 1:line + 2])
                if snippet not in seen:
                    seen.add(snippet)
                    selected.add(span[0])
                    covered.update(span)
        result.tail.extend(
            (checkouts[repo], path, line)
            for _, (repo, path, line) in hits if (repo, path, line) in selected
        )
    else:
        for _, (repo, path, line) in hits:
            if (repo, path, line) not in covered:
                result.tail.append((checkouts[repo], path, line))
                covered.update((repo, path, n) for n in range(line, line + 3))
    return result


def _project_living_root(
    workspace: Path | list[Path],
    project: str | None,
    scope: dict[str, Path],
) -> Path | None:
    """Return a project-level root distinct from member checkouts, if any."""
    if project is not None:
        manifest = Path(project).expanduser().resolve()
        candidate = manifest.parent.parent if manifest.parent.name == ".repobrain" else manifest.parent
    elif isinstance(workspace, Path):
        candidate = workspace.expanduser().resolve()
    else:
        return None
    member_roots = {path.expanduser().resolve() for path in scope.values()}
    return None if candidate in member_roots else candidate


def _discovered_symbols(result: EvidenceSet) -> dict[str, list[str]]:
    """Extract declared symbol names from matched evidence/tail lines for living-knowledge matching."""
    found: dict[str, list[str]] = {}

    def _record_line(repo_name: str, text: str) -> None:
        bucket = found.setdefault(repo_name, [])
        for start, end in _declared_names(text):
            name = text[start:end].strip()
            if len(name) >= 2 and name not in bucket:
                bucket.append(name)

    for item in result.items:
        repo_name = item["repo"]
        for line_text in str(item.get("text") or "").splitlines():
            _record_line(repo_name, line_text)
    for checkout, path, line_no in result.tail[:32]:
        lines = checkout.lines(path)
        if not lines:
            continue
        lo = max(1, line_no - 5)
        hi = min(len(lines), max(line_no + 5, 50 if line_no == 1 else line_no + 5))
        for idx in range(lo - 1, hi):
            _record_line(checkout.name, lines[idx])
    return found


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
    schema: str = "context.v1",
    cursor: str | None = None,
    _pinned: Path | None = None,
) -> dict:
    """Locate current code across scoped Git checkouts without running an LLM."""
    if schema not in ("context.v1", "context.v2"):
        raise ValueError("Use context.v1 or context.v2.")
    rich = schema == "context.v2"
    if cursor and not rich:
        raise ValueError("A continuation requires context.v2.")
    if type(budget) is not int or not MIN_BUDGET <= budget <= MAX_BUDGET:
        raise ValueError(f"Budget must be between {MIN_BUDGET} and {MAX_BUDGET} JSON characters.")
    if expand and (task or anchors or files or impact):
        raise ValueError("Use --expand separately from query terms and --impact.")
    terms = _terms(task, anchors or [], bounded_task=rich)
    words = [] if anchors else _task_words(terms)
    search_terms = words if len(words) > 1 else terms
    if not terms and not expand and not files:
        if task.strip():
            raise ValueError(
                "Task text produced no searchable terms. Retry with --anchor SYMBOL "
                "(or MCP anchors) for an exact identifier, or supply a file."
            )
        raise ValueError(
            "Supply a code anchor, file, searchable task or evidence reference."
        )
    for value in files or []:
        _normalized_file_path(value)
    scope = resolve_scope(workspace, project, repos, discover=discover)
    selected = _file_keys(files or [], scope)
    checkouts, states = {}, []
    with ThreadPoolExecutor(max_workers=min(len(scope), 4)) as pool:
        jobs = {
            name: pool.submit(load_checkout, name, root, search_terms, expanding=bool(expand),
                              analysis=rich, pinned=_pinned)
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
                    {"id": name, "state": "unavailable", "error": redact_secrets(str(exc))}
                )
    project_root = _project_living_root(workspace, project, scope)
    living_roots = [repo.root for repo in checkouts.values()]
    if project_root is not None:
        living_roots.append(project_root)
    # A cursor issued before the first-page selection change must not
    # resume at an offset computed under a different packing policy.
    query = (task, anchors, files, impact, expand, "recurring-evidence-v2")
    page = Page.for_query(scope, checkouts, query, cursor, living_roots=living_roots) if rich else None
    if expand:
        result = EvidenceSet(items=_expand(checkouts, expand))
    else:
        # Discard every edge from a damaged member, including indirect links.
        while True:
            try:
                matches = rank_claims(checkouts, task, anchors or [], selected) if rich else []
                result = _collect(
                    checkouts, terms, selected, impact, page=page, matches=matches, words=words,
                )
                break
            except _InvalidMember as exc:
                del checkouts[exc.name]
                states.append({"id": exc.name, "state": "unavailable", "error": redact_secrets(exc)})
    need_living = (
        not page
        or (page.kind != "repos" and not (page.kind == "evidence" and page.is_continuation))
    )
    living = (
        collect_living_knowledge(
            checkouts,
            task=task,
            anchors=anchors or [],
            terms=terms,
            selected=selected,
            result=result,
            discovered_symbols=_discovered_symbols(result),
            project_root=project_root,
        )
        if need_living
        else None
    )
    for repo in checkouts.values():
        state = repo.metadata()
        if rich:
            state["analysis"] = repo.analysis
            if repo.rejected_claims:
                state["rejected_claims"] = repo.rejected_claims
        states.append(state)
    states.sort(key=lambda row: row["id"])
    if page:
        response = pack_task(states, result, budget=budget, page=page, living_knowledge=living)
    else:
        out = {
            "schema": "context.v1", "partial": len(checkouts) != len(scope), "repos": states,
            "matches": len(result), "link_limit_reached": result.edge_limit,
        }
        # v1 retains its original conservative lexical-tail bound.
        bound = min(len(result), max(len(result.items), budget // 80))
        items = [result.row(i) for i in range(bound)]
        response = _pack(out, items, result.links, result.effects, budget, living_knowledge=living)
    for repo in checkouts.values():
        repo.verify()
    return response
