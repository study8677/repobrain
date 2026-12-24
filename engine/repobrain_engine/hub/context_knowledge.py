"""Rank published observations and bind them to live, checkout-local source."""

from __future__ import annotations

import ast
import hashlib
import re
from collections import Counter
from dataclasses import dataclass

from ._utils import redact_secrets
from .context_index import Checkout, matching_paths, read_source
from .context_evidence import source_item
from .contracts import GroupFactsDocument, ModuleClaim
from .fact_extraction import is_test_source


@dataclass(frozen=True)
class Match:
    repo: str
    claim: ModuleClaim
    score: int

    @property
    def file(self) -> str:
        return self.claim.evidence[0].file

    @property
    def location(self) -> tuple[str, str]:
        return self.repo, self.file


def _tokens(value: str) -> set[str]:
    """Match identifiers, words and adjacent CJK pairs without a translation call."""
    words = re.findall(r"[a-z0-9_]{2,}|[\u3400-\u9fff]{2,}", value.casefold())
    return {
        part
        for word in words
        for part in ([word] if word.isascii() else [word[i : i + 2] for i in range(len(word) - 1)])
    } - {
        "which",
        "how",
        "from",
        "for",
        "the",
        "what",
        "who",
        "and",
        "where",
        "如何",
        "什么",
        "哪些",
        "负责",
        "怎么",
        "是否",
        "哪个",
        "这个",
    }


def _literal_match(term: str, task: str) -> bool:
    if term not in task:
        return False
    # Bound identifier ends only. CJK phrases and punctuation need no word break.
    left = r"\b" if re.match(r"\w", term[0], re.ASCII) else ""
    right = r"\b" if re.match(r"\w", term[-1], re.ASCII) else ""
    return re.search(left + re.escape(term) + right, task, re.ASCII) is not None


def _score(claim: ModuleClaim, task: str, words: set[str], anchors: set[str]) -> int:
    terms = {s.casefold() for s in [claim.symbol, *claim.terms] if s.strip()}
    if anchors:
        return 100 if anchors & terms else 0
    if not task:
        return 1
    hits = _tokens(" ".join(terms)) & words
    statement = _tokens(claim.statement + " " + claim.condition) & words
    literal = max((len(t) for t in terms if len(t) >= 2 and _literal_match(t, task)), default=0)
    return 3 * len(hits) + len(statement) + min(literal, 12)


def _group_matches(
    repo: Checkout,
    group_id: str,
    saved: dict,
    task: str,
    words: set[str],
    anchors: set[str],
    files: set[tuple[str, str]],
) -> list[Match]:
    expected = repo.snapshot["groups"][group_id]
    if not isinstance(saved, dict) or not isinstance(expected, dict):
        raise ValueError("Invalid group.")
    inputs = saved.get("inputs")
    if not isinstance(inputs, dict) or set(inputs) != {
        name.removeprefix("[summary] ") for name in expected["files"]
    }:
        raise ValueError("Invalid group membership.")
    if repo.changed.intersection(inputs) or not inputs.keys() <= repo.files:
        repo.analysis = "stale"
        return []
    doc = GroupFactsDocument.model_validate(saved["document"], strict=True)
    if (doc.module, doc.group_name) != (expected["module"], expected["group_name"]):
        raise ValueError("Wrong facts group.")
    repo.rejected_claims += int(saved["rejected"])
    matches = []
    for claim in doc.claims:
        if len(claim.evidence) != 1 or not claim.symbol or claim.evidence[0].file not in inputs:
            raise ValueError("Unscoped claim.")
        span = claim.evidence[0]
        if files and (repo.name, span.file) not in files:
            continue
        score = _score(claim, task, words, anchors)
        if score:
            matches.append(Match(repo.name, claim, score))
    return matches


def _current(match: Match, repo: Checkout, inputs: dict, digests: dict) -> bool:
    for name, digest in inputs.items():
        if name not in digests:
            source = read_source(repo.root, name)
            if source is None:
                return False
            digests[name] = hashlib.sha256(source.encode()).hexdigest()
            repo.matches.setdefault(name, source.splitlines())
        if digest != digests[name]:
            return False
        # Re-read even non-cited group inputs in Checkout.verify().
        repo.reference(name, 1, 1)
    claim = match.claim
    span = claim.evidence[0]
    lines = repo.lines(span.file)
    excerpt = "\n".join(lines[span.start_line - 1 : span.end_line])
    return bool(
        span.end_line <= len(lines)
        and span.excerpt
        and span.excerpt in excerpt
        and claim.symbol in excerpt
        and claim.symbol in claim.statement
    )


def rank_claims(
    checkouts: dict[str, Checkout],
    task: str,
    anchors: list[str],
    files: set[tuple[str, str]],
) -> list[Match]:
    """Never use a claim outside the selected repositories or from a changed input."""
    normalized = task.strip().casefold()
    words = _tokens(normalized)
    exact = {a.strip().casefold() for a in anchors}
    ranked = []
    for repo in checkouts.values():
        repo.rejected_claims = 0
        for key, group in repo.snapshot.get("_facts", {}).items():
            try:
                found = _group_matches(repo, key, group, normalized, words, exact, files)
            except (KeyError, ValueError, TypeError, AttributeError):
                repo.analysis = "invalid"
                continue
            ranked.extend((match, group["inputs"]) for match in found)

    ranked.sort(
        key=lambda pair: (
            -pair[0].score,
            pair[0].repo,
            pair[0].file,
            pair[0].claim.evidence[0].start_line,
        )
    )
    current = []
    digests = {name: {} for name in checkouts}
    for match, inputs in ranked:
        repo = checkouts[match.repo]
        if _current(match, repo, inputs, digests[match.repo]):
            current.append(match)
        else:
            repo.analysis = "stale"
    return current


def add_claims(
    checkouts: dict[str, Checkout],
    matches: list[Match],
    items: list[dict],
    covered: set[tuple[str, str, int]],
) -> list[dict]:
    """Reuse contract snippets when they already cover the complete claim range."""
    rows = []
    by_file: dict[tuple[str, str], list[int]] = {}
    for i, item in enumerate(items):
        by_file.setdefault((item["repo"], item["path"]), []).append(i)
    for match in matches:
        claim = match.claim
        span = claim.evidence[0]
        start, end = span.start_line, span.end_line
        indices = by_file.setdefault(match.location, [])
        index = next(
            (i for i in indices if items[i]["lines"][0] <= start and items[i]["lines"][1] >= end), None
        )
        if index is None:
            index = len(items)
            indices.append(index)
            item = source_item(checkouts[match.repo], span.file, start, end, "source")
            item["symbol"] = claim.symbol
            items.append(item)
            covered.update((match.repo, span.file, n) for n in range(start, end + 1))
        rows.append(
            {
                "index": index,
                "symbol": redact_secrets(claim.symbol),
                "kind": claim.claim_type,
                "statement": redact_secrets(claim.statement),
                "condition": redact_secrets(claim.condition),
                "exceptions": [redact_secrets(s) for s in claim.exceptions],
                "support": "source_located",
                "origin": "model",
                "reviewed": claim.reviewed,
            }
        )
    return rows


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    """Map module-level ``from x import name as alias`` aliases to their original names.

    An alias that the file also binds anywhere else is ambiguous and left out.
    """
    bound: Counter[str | None] = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            bound[node.asname or node.name.split(".")[0]] += 1
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound[node.id] += 1
        elif isinstance(node, ast.arg):
            bound[node.arg] += 1
        elif isinstance(node, ast.MatchMapping):
            bound[node.rest] += 1
        elif isinstance(
            node,
            ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.ExceptHandler | ast.MatchAs | ast.MatchStar,
        ):
            bound[node.name] += 1
    return {
        item.asname: item.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for item in node.names
        if item.asname and bound[item.asname] == 1
    }


def _python_test_calls(source: str, symbols: set[str]) -> dict[str, int]:
    """Find actual call expressions. Comments and string examples are not tests."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return {}
    aliases = _import_aliases(tree)
    found = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Name):
            name = aliases.get(fn.id, fn.id)
        else:
            name = fn.attr if isinstance(fn, ast.Attribute) else None
        if name in symbols:
            found.setdefault(name, node.lineno)
    return found


def add_test_locations(checkouts: dict[str, Checkout], items: list[dict]) -> None:
    """Suggest local test call sites for matched symbols without claiming test execution."""
    for name, repo in checkouts.items():
        symbols = list(
            dict.fromkeys(
                row["symbol"]
                for row in items
                if row["repo"] == name
                and row.get("symbol")
                and not row.get("gap")
                and re.fullmatch(r"[a-zA-Z_]\w{2,127}", row["symbol"])
            )
        )[:32]
        if not symbols:
            continue
        candidates = {p for p in repo.files if p.endswith(".py") and is_test_source(p, "")}
        if not candidates:
            continue
        remaining = set(symbols)
        for path in sorted(matching_paths(repo.root, symbols) & candidates):
            text = read_source(repo.root, path)
            if text is None:
                continue
            calls = _python_test_calls(text, remaining)
            for symbol, line in calls.items():
                repo.matches.setdefault(path, text.splitlines())
                row = source_item(repo, path, max(1, line - 2), line + 1, "test")
                row["symbol"] = symbol
                items.append(row)
                remaining.remove(symbol)
            if not remaining:
                break
