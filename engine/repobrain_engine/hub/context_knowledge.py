"""Rank published observations and bind them to live, checkout-local source."""

from __future__ import annotations

import ast
import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ._utils import redact_secrets
from .context_evidence import EvidenceSet, source_item
from .context_index import Checkout, matching_paths, read_source
from .contracts import GroupFactsDocument, ModuleClaim
from .fact_extraction import is_test_source
from .living_knowledge import (
    DECISIONS_FILENAME,
    GUARDRAILS_FILENAME,
    LEGACY_DECISIONS_RELPATH,
    PITFALLS_FILENAME,
    RULES_FILENAME,
    _read_control_bytes,
    _read_snapshot,
    _safe_control_path,
    query_living_knowledge,
    select_recurring_pitfalls,
)

# Ordinary recurring pitfalls surfaced across all repositories of one request.
MAX_CONTEXT_PITFALLS = 3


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
        raise TypeError("Invalid group.")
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


def _test_import_aliases(tree: ast.Module, symbols: set[str]) -> dict[str, ast.alias]:
    """Only trust explicit module-level imports with a single binding in the file."""
    aliases = {
        item.asname: item
        for stmt in tree.body
        if isinstance(stmt, ast.ImportFrom)
        for item in stmt.names
        if item.asname and (item.name in symbols or item.asname in symbols)
    }
    if not aliases:
        return {}
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            name = node.asname or node.name.split(".")[0]
            if name == "*":
                return {}
            if aliases.get(name) is node:
                continue
        elif isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            name = node.id
        elif isinstance(node, ast.arg):
            name = node.arg
        elif isinstance(node, (
            ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
            ast.ExceptHandler, ast.MatchAs, ast.MatchStar,
        )):
            name = node.name
        elif isinstance(node, ast.MatchMapping):
            name = node.rest
        else:
            continue
        aliases.pop(name, None)
    return aliases


def _python_test_calls(source: str, symbols: set[str]) -> dict[str, int]:
    """Find actual call expressions. Comments and string examples are not tests."""
    try:
        tree = ast.parse(source.removeprefix("\ufeff"))
    except (SyntaxError, ValueError, RecursionError):
        return {}
    aliases = _test_import_aliases(tree, symbols)
    found = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
        if isinstance(fn, ast.Name) and name in aliases:
            imported = aliases[name]
            if (node.lineno, node.col_offset) <= (imported.lineno, imported.col_offset):
                continue
            name = imported.name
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


_LIVING_KNOWLEDGE_FILES = (
    RULES_FILENAME,
    PITFALLS_FILENAME,
    DECISIONS_FILENAME,
    GUARDRAILS_FILENAME,
    LEGACY_DECISIONS_RELPATH,
)
_PATH_HINT_RE = re.compile(r"(?<![:\w/])(?:\./)?(?:[\w.-]+/)+[\w.-]*")
_MODULE_SUFFIXES = (".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".rb")


def _living_knowledge_paths(root: Path) -> list[Path]:
    root = root.expanduser().resolve()
    return [path for name in _LIVING_KNOWLEDGE_FILES
            if (path := _safe_control_path(root, name)).exists()]


def _fingerprints(root: Path) -> list[tuple[str, str]]:
    result = []
    for path in _living_knowledge_paths(root):
        data = _read_control_bytes(path).replace(b"\r\n", b"\n")
        result.append((str(path), hashlib.sha256(data).hexdigest()))
    return result


def has_living_knowledge(root: Path) -> bool:
    """Return True when ``root`` has at least one living-knowledge file."""
    return bool(_living_knowledge_paths(root))


def living_knowledge_fingerprint_parts(roots: Iterable[Path]) -> list[tuple[str, str]]:
    """Return deterministic ``(path, sha256)`` pairs for existing living-knowledge files."""
    parts: list[tuple[str, str]] = []
    seen: set[Path] = set()
    for root in roots:
        resolved = root.expanduser().resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        parts.extend(_read_snapshot(resolved, lambda resolved=resolved: _fingerprints(resolved)))
    return parts


_GENERIC_PATH_ROOTS = frozenset({"src", "lib", "pkg", "app", "apps", "packages", "engine", "cli", "tests", "test"})


def _extract_path_hints(task: str, anchors: Sequence[str]) -> list[str]:
    """Extract workspace-relative path or directory prefixes mentioned in the query."""
    hints: list[str] = []
    for text in (task, *anchors):
        if not text:
            continue
        for match in _PATH_HINT_RE.finditer(text):
            raw = match.group(0).strip().rstrip(".,;:!?)'\"")
            while raw.startswith("./"):
                raw = raw[2:]
            raw = raw.rstrip("/")
            if not raw or ".." in raw.split("/") or "://" in raw:
                continue
            if raw not in hints:
                hints.append(raw)
    return hints


def _sanitize_query_paths(text: str) -> str:
    """Replace inline path prefixes with their non-generic segments so 'src/' does not match every src/ record."""
    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0).strip().rstrip(".,;:!?)'\"")
        if "://" in raw or ".." in raw.split("/"):
            return match.group(0)
        parts = [p for p in raw.removeprefix("./").strip("/").split("/") if p]
        useful: list[str] = []
        for idx, part in enumerate(parts):
            if idx == 0 and part.casefold() in _GENERIC_PATH_ROOTS:
                continue
            stem = part
            for suffix in _MODULE_SUFFIXES:
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            if stem and stem not in ("__init__", "index", "main"):
                useful.append(stem)
        return " ".join(useful)

    return _PATH_HINT_RE.sub(_replace, text)


def _module_variants(path: str) -> list[str]:
    """Derive dotted module names (e.g. ``billing.refund``) from a POSIX source path."""
    cleaned = path.strip().removeprefix("./").rstrip("/")
    if not cleaned or "/" not in cleaned:
        return []
    stem = cleaned
    for suffix in _MODULE_SUFFIXES:
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    stem = stem.removesuffix("/__init__")
    parts = [p for p in stem.split("/") if p]
    if len(parts) < 2:
        return []
    variants = [".".join(parts)]
    if parts[0] in {"src", "lib", "pkg", "engine", "cli"} and len(parts) >= 3:
        variants.append(".".join(parts[1:]))
    return variants


def _status_tag(record: Mapping[str, Any], default: str) -> str:
    if record.get("is_expired"):
        return "[EXPIRED]"
    if record.get("is_drifted"):
        return "[NEEDS_REVIEW - SOURCE DRIFTED]"
    return "[GUARDRAIL]" if record.get("was_graduated") else default


def _priority_label(record: Mapping[str, Any]) -> str:
    if record.get("is_expired"):
        return "expired"
    if record.get("is_drifted"):
        return "needs_review"
    if record.get("status") == "graduated_to_guardrail":
        return "guardrail"
    return "active"


def _status_rank(record: Mapping[str, Any]) -> int:
    status = record.get("status")
    if status == "graduated_to_guardrail":
        return 0
    if status in ("active", "advisory_reminder"):
        return 1
    if status == "needs_review":
        return 2
    return 3


def _shape_anchor(anchor: Mapping[str, Any]) -> dict[str, Any]:
    shaped: dict[str, Any] = {"file": str(anchor["file"])}
    if anchor.get("line") is not None:
        shaped["line"] = anchor["line"]
    if anchor.get("end_line") is not None and anchor.get("end_line") != anchor.get("line"):
        shaped["end_line"] = anchor["end_line"]
    if anchor.get("symbol"):
        shaped["symbol"] = redact_secrets(str(anchor["symbol"]))
    if anchor.get("quote"):
        shaped["quote"] = redact_secrets(str(anchor["quote"]))[:200]
    return shaped


def _shape_drift(drift: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "file": str(item["file"]),
            "reason": str(item["reason"]),
            "detail": redact_secrets(str(item["detail"])),
        }
        for item in drift
    ]


def _shape_guardrail(guardrail: Mapping[str, Any], *, repo: str | None) -> dict[str, Any]:
    shaped = _shape_embedded_guardrail(guardrail)
    shaped["title"] = redact_secrets(str(guardrail["title"]))
    shaped["message"] = redact_secrets(str(guardrail["message"]))
    if repo is not None:
        shaped["repo"] = repo
    if guardrail.get("pitfall_id") is not None:
        shaped["pitfall_id"] = guardrail["pitfall_id"]
    if "pitfall_status" in guardrail and guardrail["pitfall_status"] is not None:
        shaped["pitfall_status"] = guardrail["pitfall_status"]
    if "is_fresh" in guardrail:
        shaped["is_fresh"] = bool(guardrail["is_fresh"])
    return shaped


def _shape_embedded_guardrail(guardrail: Mapping[str, Any]) -> dict[str, Any]:
    shaped: dict[str, Any] = {
        "id": str(guardrail["id"]),
        "scope_glob": list(guardrail.get("scope_glob") or []),
    }
    if guardrail.get("case_sensitive") is False:
        shaped["case_sensitive"] = False
    if guardrail.get("match_comments"):
        shaped["match_comments"] = True
    if guardrail.get("matcher"):
        shaped["matcher"] = guardrail["matcher"]
    if guardrail.get("forbidden_calls"):
        shaped["forbidden_calls"] = guardrail["forbidden_calls"]
    if guardrail.get("forbidden_regex") is not None:
        shaped["forbidden_regex"] = guardrail["forbidden_regex"]
    if guardrail.get("exclude_glob"):
        shaped["exclude_glob"] = list(guardrail["exclude_glob"])
    if guardrail.get("source"):
        shaped["source"] = guardrail["source"]
    return shaped


def _shape_pitfall(item: Mapping[str, Any], *, repo: str | None) -> dict[str, Any]:
    shaped: dict[str, Any] = {
        "id": str(item["id"]),
        "title": redact_secrets(str(item["title"])),
        "tag": _status_tag(item, "[PITFALL]"),
        "priority": _priority_label(item),
        "status": str(item["status"]),
        "base_status": str(item["base_status"]),
        "confidence": item["confidence"],
        "decay_factor": item["decay_factor"],
        "promotion_eligible": item["promotion_eligible"],
        "promotion_reason": item["promotion_reason"],
        "is_fresh": bool(item["is_fresh"]),
        "is_drifted": bool(item["is_drifted"]),
        "is_expired": bool(item["is_expired"]),
        "was_graduated": bool(item["was_graduated"]),
        "recurrence_count": int(item["recurrence_count"]),
        "symptom": redact_secrets(str(item["symptom"])),
        "prevention_rule": redact_secrets(str(item["prevention_rule"])),
    }
    if repo is not None:
        shaped["repo"] = repo
    if item.get("root_cause"):
        shaped["root_cause"] = redact_secrets(str(item["root_cause"]))
    if item.get("scope"):
        shaped["scope"] = list(item["scope"])
    if item.get("anchors"):
        shaped["anchors"] = [_shape_anchor(a) for a in item["anchors"]]
    if item.get("expires_at") is not None:
        shaped["expires_at"] = item["expires_at"]
    if item.get("drift_reasons"):
        shaped["drift_reasons"] = [redact_secrets(str(r)) for r in item["drift_reasons"]]
    if item.get("drift"):
        shaped["drift"] = _shape_drift(item["drift"])
    if item.get("guardrail") is not None:
        shaped["guardrail"] = _shape_embedded_guardrail(item["guardrail"])
    if item.get("source"):
        shaped["source"] = str(item["source"])
    if "score" in item:
        shaped["score"] = int(item["score"])
    if item.get("match_reasons"):
        shaped["match_reasons"] = list(item["match_reasons"])[:3]
    return shaped


def _shape_decision(item: Mapping[str, Any], *, repo: str | None) -> dict[str, Any]:
    shaped: dict[str, Any] = {
        "id": str(item["id"]),
        "title": redact_secrets(str(item["title"])),
        "tag": _status_tag(item, "[DECISION]"),
        "priority": _priority_label(item),
        "status": str(item["status"]),
        "base_status": str(item["base_status"]),
        "confidence": item["confidence"],
        "decay_factor": item["decay_factor"],
        "promotion_eligible": item["promotion_eligible"],
        "promotion_reason": item["promotion_reason"],
        "is_fresh": bool(item["is_fresh"]),
        "is_drifted": bool(item["is_drifted"]),
        "is_expired": bool(item["is_expired"]),
        "decision": redact_secrets(str(item["decision"])),
    }
    if repo is not None:
        shaped["repo"] = repo
    if item.get("rationale"):
        shaped["rationale"] = redact_secrets(str(item["rationale"]))
    if item.get("invariants"):
        shaped["invariants"] = [redact_secrets(str(inv)) for inv in item["invariants"]]
    if item.get("scope"):
        shaped["scope"] = list(item["scope"])
    if item.get("anchors"):
        shaped["anchors"] = [_shape_anchor(a) for a in item["anchors"]]
    if item.get("expires_at") is not None:
        shaped["expires_at"] = item["expires_at"]
    if item.get("legacy"):
        shaped["legacy"] = True
    if item.get("drift_reasons"):
        shaped["drift_reasons"] = [redact_secrets(str(r)) for r in item["drift_reasons"]]
    if item.get("drift"):
        shaped["drift"] = _shape_drift(item["drift"])
    if item.get("source"):
        shaped["source"] = str(item["source"])
    if "score" in item:
        shaped["score"] = int(item["score"])
    if item.get("match_reasons"):
        shaped["match_reasons"] = list(item["match_reasons"])[:3]
    return shaped


def _context_warnings(warnings: list[str]) -> list[str]:
    """Summarize repeated diagnostics per store without hiding single IDs."""
    groups: dict[str, list[str]] = {}
    for warning in warnings:
        match = re.match(r"^\[(EXPIRED|NEEDS_REVIEW)\] (pitfall|decision) ", warning)
        key = match[0] if match else warning
        groups.setdefault(key, []).append(warning)
    result = []
    for key, group in groups.items():
        if len(group) == 1:
            result.append(group[0])
        else:
            source = PITFALLS_FILENAME if "pitfall" in key else DECISIONS_FILENAME
            result.append(f"{key}count={len(group)}. Review .repobrain/{source}")
    return result


def collect_living_knowledge(
    checkouts: Mapping[str, Checkout],
    *,
    task: str,
    anchors: Sequence[str],
    terms: Sequence[str],
    selected: set[tuple[str, str]],
    result: EvidenceSet,
    discovered_symbols: Mapping[str, Sequence[str]] | None = None,
    project_root: Path | None = None,
) -> dict[str, Any] | None:
    """Query living project knowledge across active checkouts (and optional project root).

    Returns ``None`` when no living-knowledge files exist or nothing matches so
    workspaces without living knowledge pay zero budget overhead.
    """
    targets: list[tuple[str, Path, bool]] = []
    seen_roots: set[Path] = set()
    for name in sorted(checkouts):
        root = checkouts[name].root.expanduser().resolve()
        if root not in seen_roots and has_living_knowledge(root):
            seen_roots.add(root)
            targets.append((name, root, False))
    if project_root is not None:
        resolved_project = project_root.expanduser().resolve()
        if resolved_project not in seen_roots and has_living_knowledge(resolved_project):
            seen_roots.add(resolved_project)
            targets.append(("project", resolved_project, True))
    if not targets:
        return None

    hint_paths = _extract_path_hints(task, anchors)
    query_parts = [
        _sanitize_query_paths(part.strip())
        for part in (task, *anchors)
        if part and part.strip()
    ]
    query_text = " ".join(dict.fromkeys(p.strip() for p in query_parts if p.strip()))
    base_symbols = list(
        dict.fromkeys(
            s.strip()
            for s in (*anchors, *terms)
            if s and s.strip() and s.strip().casefold() not in _GENERIC_PATH_ROOTS
        )
    )

    paths_by_repo: dict[str, list[str]] = {name: [] for name in checkouts}
    # Module aliases are for retrieval only. Never let tests.pay bypass a
    # guardrail exclusion on tests/pay.py.
    files_by_repo: dict[str, set[str]] = {name: set() for name in checkouts}
    symbols_by_repo: dict[str, list[str]] = {name: list(base_symbols) for name in checkouts}

    def _add_path(repo_name: str, rel_path: str, *, is_file: bool = True) -> None:
        if is_file:
            files_by_repo[repo_name].add(rel_path)
        bucket = paths_by_repo.setdefault(repo_name, [])
        if rel_path and rel_path not in bucket:
            bucket.append(rel_path)
        for variant in _module_variants(rel_path):
            if variant not in bucket:
                bucket.append(variant)

    def _add_symbol(repo_name: str, symbol: str) -> None:
        cleaned = symbol.strip()
        if not cleaned:
            return
        bucket = symbols_by_repo.setdefault(repo_name, list(base_symbols))
        if cleaned not in bucket:
            bucket.append(cleaned)

    for repo_name, rel_path in sorted(selected):
        if repo_name in checkouts:
            _add_path(repo_name, rel_path)
    for item in result.items:
        repo_name = item["repo"]
        if repo_name not in checkouts:
            continue
        _add_path(repo_name, item["path"])
        if item.get("symbol"):
            _add_symbol(repo_name, str(item["symbol"]))
    for claim in result.claims:
        idx = claim.get("index")
        if isinstance(idx, int) and 0 <= idx < len(result.items):
            repo_name = result.items[idx]["repo"]
            if claim.get("symbol"):
                _add_symbol(repo_name, str(claim["symbol"]))
    for checkout, rel_path, _ in result.tail:
        if checkout.name in checkouts:
            _add_path(checkout.name, rel_path)
    for repo_name, syms in (discovered_symbols or {}).items():
        if repo_name in checkouts:
            for sym in syms:
                _add_symbol(repo_name, sym)
    for repo_name in checkouts:
        for hint in hint_paths:
            _add_path(repo_name, hint, is_file=(checkouts[repo_name].root / hint).is_file())

    all_pitfalls: list[dict[str, Any]] = []
    all_decisions: list[dict[str, Any]] = []
    all_guardrails: list[dict[str, Any]] = []
    all_rules: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    seen_guardrails: set[tuple[str | None, str]] = set()
    multi_target = len(checkouts) > 1 or project_root is not None

    for label, root, is_project in targets:
        rule_paths: set[str] = set()
        if is_project:
            query_paths: list[str] = []
            for repo_name, checkout in sorted(checkouts.items()):
                repo_root = checkout.root.expanduser().resolve()
                for rel in paths_by_repo.get(repo_name, []):
                    candidate = (repo_root / rel).resolve()
                    if ("/" in rel or candidate.exists()) and candidate.is_relative_to(root):
                        proj_rel = candidate.relative_to(root).as_posix()
                        if rel in files_by_repo[repo_name]:
                            rule_paths.add(proj_rel)
                        if proj_rel not in query_paths:
                            query_paths.append(proj_rel)
                    if rel not in query_paths:
                        query_paths.append(rel)
            for hint in hint_paths:
                if hint not in query_paths:
                    query_paths.append(hint)
            query_symbols: list[str] = []
            for syms in symbols_by_repo.values():
                for sym in syms:
                    if sym not in query_symbols:
                        query_symbols.append(sym)
        else:
            query_paths = paths_by_repo.get(label, [])
            query_symbols = symbols_by_repo.get(label, base_symbols)
            rule_paths = files_by_repo[label]

        res = query_living_knowledge(
            root,
            query_text,
            paths=query_paths,
            symbols=query_symbols,
            include_rules=True,
            max_pitfalls=MAX_CONTEXT_PITFALLS,
            recurring_only=True,
            rule_paths=sorted(rule_paths),
        )
        repo_tag = label if multi_target else None
        for pitfall in res["pitfalls"]:
            all_pitfalls.append(_shape_pitfall(pitfall, repo=repo_tag))
        for decision in res["decisions"]:
            all_decisions.append(_shape_decision(decision, repo=repo_tag))
        for guardrail in res["guardrails"]:
            key = (repo_tag, str(guardrail["id"]))
            if key not in seen_guardrails:
                seen_guardrails.add(key)
                all_guardrails.append(_shape_guardrail(guardrail, repo=repo_tag))
        if res["rules"] is not None:
            rule_entry: dict[str, Any] = {
                "path": res["rules"]["path"],
                "content": res["rules"]["content"],
                "truncated": bool(res["rules"]["truncated"]),
            }
            if repo_tag is not None:
                rule_entry["repo"] = repo_tag
            all_rules.append(rule_entry)
        for warning in _context_warnings(res["warnings"]):
            tagged = f"[{label}] {warning}" if multi_target else warning
            if tagged not in all_warnings:
                all_warnings.append(tagged)

    if not (all_pitfalls or all_decisions or all_guardrails or all_rules or all_warnings):
        return None

    all_pitfalls.sort(
        key=lambda r: (_status_rank(r), -r["score"], -r["confidence"], r.get("repo", ""), r["id"])
    )
    # Each root is already limited; apply the same limit to the combined list and
    # drop the guardrails that only came along with a pitfall left out here.
    kept_pitfalls = select_recurring_pitfalls(all_pitfalls, MAX_CONTEXT_PITFALLS)
    kept_ids = {(p.get("repo"), p["id"]) for p in kept_pitfalls}
    dropped_guardrails = {
        (p.get("repo"), p["guardrail"]["id"])
        for p in all_pitfalls
        if p.get("guardrail") and (p.get("repo"), p["id"]) not in kept_ids
    }
    all_pitfalls = kept_pitfalls
    all_guardrails = [g for g in all_guardrails if (g.get("repo"), g["id"]) not in dropped_guardrails]
    all_decisions.sort(key=lambda r: (_status_rank(r), -r.get("score", 0), r.get("repo", ""), r["id"]))
    all_guardrails.sort(
        key=lambda g: (
            not g.get("is_fresh", True),
            g.get("pitfall_status") not in (None, "graduated_to_guardrail"),
            g.get("repo", ""),
            g["id"],
        )
    )
    return {
        "guardrails": all_guardrails,
        "pitfalls": all_pitfalls,
        "decisions": all_decisions,
        "rules": all_rules,
        "warnings": all_warnings,
    }
