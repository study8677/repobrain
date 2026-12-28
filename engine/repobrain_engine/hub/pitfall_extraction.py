"""Extract review drafts and explicitly record mistakes from corrective Git hunks."""
from __future__ import annotations

import json
import re
import tokenize
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from typing import Any

from . import living_knowledge as lk
from ._constants import SOURCE_CODE_EXTS
from ._guardrail_matchers import PYTHON_SUFFIXES, Source
from ._mistake_patterns import Mistake, analyze_replacement
from ._source_paths import is_test_path
from ._utils import redact_secrets, run_git, should_skip_dir
from .storage import atomic_write_text

DRAFTS_FILENAME = "pitfall_drafts.jsonl"
_FIX = re.compile(r"^(?:fix(?:es|ed)?|bug[ -]?fix|hot[ -]?fix)\b", re.IGNORECASE)


def _git(root: Path, *args: str) -> str:
    try:
        result = run_git(args, cwd=root)
    except TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out.") from None
    if result.returncode:
        raise RuntimeError(redact_secrets(result.stderr.strip() or f"git {args[0]} failed."))
    return result.stdout


def _snapshot(root: Path, name: str, revision: str | None) -> Source:
    if revision is None:
        return Source(name, (root / name).read_bytes())
    try:
        blob = run_git(["cat-file", "blob", f"{revision}:{name}"], cwd=root, binary=True)
    except TimeoutExpired:
        raise RuntimeError("git cat-file timed out.") from None
    if blob.returncode:
        raise RuntimeError(redact_secrets(blob.stderr.decode("utf-8", errors="replace").strip()))
    return Source(name, blob.stdout)


def _production_path(name: str) -> bool:
    path = PurePosixPath(name)
    if (not name.isprintable() or name != name.strip() or name.startswith("~") or name != redact_secrets(name)
            or path.is_absolute() or ".." in path.parts or any(ch in name for ch in "\\:*?\ufffd")
            or path.suffix.lower() not in SOURCE_CODE_EXTS):
        return False
    return not is_test_path(path) and not any(should_skip_dir(part) for part in path.parts[:-1])


_PATCH = (
    "--unified=3", "--numstat", "-z", "--no-color", "--no-renames", "--no-ext-diff",
    "--no-textconv", "--diff-filter=AM",
)


def _workspace(workspace: Path | str) -> Path:
    root = Path(workspace).expanduser().resolve()
    if _git(root, "rev-parse", "--is-inside-work-tree", "--show-prefix").strip() != "true":
        raise ValueError("Use the Git workspace root for pitfall extraction.")
    return root


def _edits(patch: str) -> Iterator[tuple[str, str]]:
    """Pair lines only within a contiguous replacement block inside one hunk."""
    removed, added = [], []
    in_hunk = False
    for line in patch.split("\n"):
        if in_hunk and line.startswith(("-", "+")) and (
            not line[1:].strip() or line[1:].lstrip().startswith(("#", "//", "import ", "from "))
        ):
            continue
        if in_hunk and line.startswith("-"):
            removed.append(line[1:])
        elif in_hunk and line.startswith("+"):
            added.append(line[1:])
        elif not line.startswith("\\"):
            if len(removed) == len(added):
                yield from zip(removed, added)
            removed, added = [], []
            if line.startswith("@@ "):
                in_hunk = True


def _files(raw: str) -> Iterator[tuple[str, int, int, str]]:
    """Use Git's NUL-framed names, in patch order, even for quoted/unicode paths."""
    if not raw:
        return
    stats, separator, patch = raw.partition("\0\0")
    chunks = re.split(r"(?m)^diff --git ", patch)[1:]
    rows = stats.split("\0")
    if not separator or len(rows) != len(chunks):
        raise RuntimeError("Unexpected Git patch format.")
    for row, chunk in zip(rows, chunks):
        added, removed, name = row.split("\t", 2)
        if added != "-" and int(added) and "\n@@ " in chunk:
            yield name, int(added), int(removed), chunk


def _signals(message: str) -> list[str]:
    if re.match(r"(?i)^revert\b", message) or re.search(r"(?im)^This reverts commit [0-9a-f]{7,64}\b", message):
        return ["revert"]
    return ["fix"] if _FIX.match(message) else []


def _summary(text: str) -> str:
    safe = redact_secrets(text)
    return " ".join("".join(c if c.isprintable() else " " for c in safe).split())[:240]


def _draft(root: Path, raw: str, *, commit: str | None = None, message: str = "",
           source: str = "", failure: str = "") -> dict[str, Any] | None:
    signals = _signals(message)
    production = []
    paired = False
    for name, added, removed, patch in _files(raw):
        if is_test_path(name) and PurePosixPath(name).suffix.lower() in SOURCE_CODE_EXTS:
            paired = True
        elif removed and _production_path(name):
            path = root / name
            if path.resolve() == path and path.is_file() and path.stat().st_size <= lk.MAX_SCAN_BYTES:
                production.append((name, added, removed, patch))
    if paired:
        signals.append("paired_test")
    if failure:
        signals.append("test_failure")
    if not signals and not source:
        return None

    # A test alongside a feature alone cannot justify banning a forwarded argument.
    minimum = 80 if signals == ["paired_test"] and not source else 70
    best: Mistake | None = None
    forbidden_call = None
    for name, added, removed, patch in production:
        snapshots = []
        for old, new in _edits(patch):
            candidate = analyze_replacement(old, new)
            if not candidate or candidate.specificity < minimum or (best and candidate.specificity <= best.specificity):
                continue
            # Validate against the selected snapshot, even for partially staged fixes.
            pattern = lk._executable_pattern(candidate.regex, True)
            try:
                if not snapshots:
                    if commit:
                        snapshots.append(_snapshot(root, name, commit))
                    if source != "commit":
                        # History drafts must also be clean in the current checkout.
                        snapshots.append(_snapshot(root, name, "" if source == "staged" else None))
                call = candidate.call if snapshots[0].suffix in PYTHON_SUFFIXES else None
                if call:
                    if any(snapshot.call_lines([call]) for snapshot in snapshots):
                        continue
                elif any(pattern.search(line, timeout=lk.REGEX_TIMEOUT_SECONDS)
                         for snapshot in snapshots for line in snapshot.code_lines):
                    continue
            except (SyntaxError, tokenize.TokenError, RecursionError, UnicodeError) as exc:
                raise lk.LivingKnowledgeError(redact_secrets(f"Cannot analyze {name}: {exc}")) from exc
            best = candidate
            forbidden_call = call
            primary = name
            change = {"file": name, "added": added, "removed": removed}
    if not best:
        return None

    evidence = commit[:12] if commit else f"{source} diff"
    subject = _summary(message.partition("\n")[0])
    reason = failure or subject or f"{best.kind} replacement"
    rule = f"Never use `{best.bad}` in {primary}; use `{best.good}` instead. Evidence: {evidence} ({reason})"
    confidence = best.specificity + 10 * len(set(signals) & {"revert", "paired_test", "test_failure"})
    return {
        "id": f"git-{commit}" if commit else f"diff-{source}", "status": "draft", "commit": commit,
        "title": f"Never use `{best.bad}` in {primary}", "prevention_rule": rule,
        "symptom": failure or f"Used `{best.bad}` instead of `{best.good}`.",
        "scope": [primary], "anchors": [{"file": primary, "sha256": lk.file_sha256(root / primary)}],
        "changes": [change], "signals": signals, "specificity": best.specificity,
        "confidence": min(100, confidence), "kind": best.kind,
        "candidate_matcher": "ast_call" if forbidden_call else "regex",
        "candidate_forbidden_call": forbidden_call, "candidate_forbidden_regex": best.regex,
    }


def _show(root: Path, commit: str) -> str:
    return _git(root, "show", "--format=", "--no-show-signature", "--no-notes", *_PATCH, commit, "--")


def _append_drafts(root: Path, drafts: list[dict[str, Any]]) -> int:
    """Keep previous human edits intact. Each fix commit can contribute at most one draft."""
    with lk._store_lock(root):
        content = lk._control_text(root, DRAFTS_FILENAME)
        known = set()
        for number, line in enumerate(content.split("\n"), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    raise TypeError("Expected a draft with a string id.")
                if row["id"] in known:
                    raise ValueError("Duplicate draft id.")
                known.add(row["id"])
            except (TypeError, ValueError) as exc:
                raise lk.LivingKnowledgeError(f"{DRAFTS_FILENAME}:{number}: {exc}") from None
        new = [draft for draft in drafts if draft["id"] not in known]
        if new:
            if content and not content.endswith("\n"):
                content += "\n"
            content += "".join(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n" for d in new)
            atomic_write_text(lk._safe_control_path(root, DRAFTS_FILENAME),
                              lk._checked_content(content, DRAFTS_FILENAME), newline="")
        return len(new)


def extract_pitfalls(
    workspace: Path | str, *, since: str | None = None, limit: int = 50,
    write_drafts: bool = False, dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect up to limit recent non-merge commits. Never record occurrences or guardrails."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("--limit must be between 1 and 500.")
    root = _workspace(workspace)
    args = ["log", "--no-merges", "--no-show-signature", "--no-notes", "-z", "--format=%H%x00%B",
            f"--max-count={limit}"]
    if since is not None:
        if not since.strip():
            raise ValueError("--since requires a Git date.")
        args.append(f"--since={since}")
    fields = _git(root, *args, "HEAD", "--").split("\0")
    if fields.pop() or len(fields) % 2:
        raise RuntimeError("Unexpected Git log format.")
    drafts = []
    for commit, message in zip(fields[::2], fields[1::2]):
        draft = _draft(root, _show(root, commit), commit=commit, message=message)
        if draft:
            drafts.append(draft)
    preview = dry_run or not write_drafts
    written = _append_drafts(root, drafts) if drafts and not preview else 0
    return {"scanned": len(fields) // 2, "drafts": drafts, "dry_run": preview,
            "draft_file": f".repobrain/{DRAFTS_FILENAME}", "written": written}


def log_mistake(
    workspace: Path | str, *, from_diff: str | None = None, from_commit: str | None = None,
    test_failure: str | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    """Record the strongest concrete replacement in one explicitly selected change."""
    if (from_diff is None) == (from_commit is None):
        raise ValueError("Select exactly one of --from-diff staged|working or --from-commit SHA.")
    root = _workspace(workspace)
    failure = _summary(test_failure or "")
    if from_commit is not None:
        if not re.fullmatch(r"HEAD|[0-9a-fA-F]{4,64}", from_commit):
            raise ValueError("--from-commit requires a commit SHA or HEAD.")
        metadata = _git(root, "show", "-s", "--no-show-signature", "--no-notes", "--format=%H%x00%P%x00%B",
                        f"{from_commit}^{{commit}}", "--")
        commit, parents, message = metadata.split("\0", 2)
        if len(parents.split()) > 1:
            raise ValueError("Select a non-merge commit.")
        draft = _draft(root, _show(root, commit), commit=commit, message=message, source="commit", failure=failure)
    else:
        if from_diff not in ("staged", "working"):
            raise ValueError("--from-diff must be staged or working.")
        flags = ["--cached"] if from_diff == "staged" else []
        raw = _git(root, "diff", *flags, *_PATCH, "--")
        draft = _draft(root, raw, source=from_diff, failure=failure)
    if not draft:
        raise ValueError("No concrete production mistake with a distinguishing matcher found in this change.")
    # Do not let prose similarity overwrite an unrelated explicit guardrail.
    identity = json.dumps([draft["scope"], draft["candidate_forbidden_regex"]]).encode()
    result = lk.record_pitfall(
        root, title=draft["title"], symptom=draft["symptom"], prevention_rule=draft["prevention_rule"],
        pitfall_id="mistake-" + sha256(identity).hexdigest()[:24],
        anchors=draft["anchors"], scope=draft["scope"], scope_glob=draft["scope"],
        # A basename glob also matches nested files. Keep root-file lessons at the root.
        exclude_glob=["*/**"] if "/" not in draft["scope"][0] else [],
        forbidden_calls=[draft["candidate_forbidden_call"]] if draft["candidate_forbidden_call"] else [],
        forbidden_regex=draft["candidate_forbidden_regex"], dry_run=dry_run,
    )
    return {**result, "draft": draft}
