"""Extract review-only candidates from corrective Git hunks."""
from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator
from hashlib import sha256
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from typing import Any

from ._constants import SOURCE_CODE_EXTS
from ._mistake_patterns import Mistake, analyze_replacement
from ._source_paths import is_test_path
from ._utils import batch_redactor, redact_secrets, run_git, should_skip_dir
from .failure_signals import ingest_failure_signals, parse_test_failures
from .pitfalls.drafts import (
    DRAFTS_FILENAME,
    candidate_draft,
    capture,
    incident_fingerprint,
)
from .pitfalls.files import _workspace_root
from .pitfalls.models import MAX_SCAN_BYTES

__all__ = [
    "DRAFTS_FILENAME", "diff_candidate", "extract_pitfalls",
    "incident_fingerprint", "ingest_failure_signals", "log_mistake",
]

MAX_COMMITS = 500

_EXTENSIONS = SOURCE_CODE_EXTS | {".sql", ".bash", ".zsh", ".cc", ".cxx", ".mjs", ".cjs", ".mts", ".cts"}
_FIX = re.compile(r"^(?:fix(?:es|ed)?|bug[ -]?fix|hot[ -]?fix)\b", re.IGNORECASE)


def _git(root: Path, *args: str) -> str:
    try:
        result = run_git(args, cwd=root)
    except TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out.") from None
    if result.returncode:
        raise RuntimeError(redact_secrets(result.stderr.strip() or f"git {args[0]} failed."))
    return result.stdout


def read_blob(root: Path, spec: str) -> bytes:
    """Read bytes directly from the selected object, including :./path in the index."""
    try:
        size = run_git(["cat-file", "-s", spec], cwd=root)
        if size.returncode:
            raise RuntimeError(redact_secrets(size.stderr.strip() or "Cannot size Git blob."))
        if int(size.stdout) > MAX_SCAN_BYTES:
            raise ValueError("Git blob exceeds MAX_SCAN_BYTES.")
        blob = run_git(["show", "--no-textconv", spec], cwd=root, binary=True)
    except TimeoutExpired:
        raise RuntimeError("Git blob read timed out.") from None
    if blob.returncode:
        raise RuntimeError(redact_secrets(blob.stderr.decode("utf-8", errors="replace").strip()))
    if len(blob.stdout) != int(size.stdout):
        raise ValueError("Git blob changed during capture.")
    return blob.stdout


def _production_path(name: str) -> bool:
    path = PurePosixPath(name)
    if (not name.isprintable() or name != name.strip() or name.startswith("~") or name != redact_secrets(name)
            or path.is_absolute() or ".." in path.parts or any(ch in name for ch in "\\:*?\ufffd")
            or path.suffix.lower() not in _EXTENSIONS):
        return False
    return not is_test_path(path) and not any(should_skip_dir(part) for part in path.parts[:-1])


_PATCH = (
    "--full-index", "--unified=3", "--numstat", "-z", "--no-color", "--no-renames", "--no-ext-diff",
    "--no-textconv", "--diff-filter=AM",
)


def _workspace(workspace: Path | str) -> Path:
    root = Path(workspace).expanduser().resolve()
    if _git(root, "rev-parse", "--is-inside-work-tree", "--show-prefix").strip() != "true":
        raise ValueError("Use the Git workspace root for pitfall extraction.")
    return root


def _edits(patch: str, redact: Callable[[str], str] = redact_secrets) -> Iterator[tuple[str, str, list[int]]]:
    """Keep contiguous replacements together, including unequal multiline rewrites."""
    removed, added = [], []
    number = 0
    for line in [*patch.split("\n"), ""]:
        if number and line.startswith("-"):
            removed.append((number, line[1:]))
            number += 1
        elif number and line.startswith("+"):
            added.append(line[1:])
        elif not line.startswith("\\"):
            if removed and added:
                old = "\n".join(text for _, text in removed)
                new = "\n".join(added)
                if old == redact(old) and new == redact(new):
                    yield old, new, [removed[0][0], removed[-1][0]]
                    if max(len(removed), len(added)) > 1:
                        before = [(n, t) for n, t in removed if _code(t)]
                        after = [t for t in added if _code(t)]
                        if len(before) == len(after):
                            for (n, text), replacement in zip(before, after):
                                yield text, replacement, [n, n]
            removed, added = [], []
            if header := re.match(r"@@ -(\d+)", line):
                number = int(header[1])
            elif number and line.startswith(" "):
                number += 1


def _code(text: str) -> bool:
    return bool(text.strip()) and not text.lstrip().startswith(("#", "//", "import ", "from "))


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


def _still_present(name: str, text: str, candidate: Mistake) -> bool:
    """Avoid suggesting a file-wide replacement when Python still aliases the call."""
    if re.search(candidate.regex, text):
        return True
    if not name.endswith(".py") or not candidate.bad.endswith("(...)"):
        return False
    target = candidate.bad.removesuffix("(...)")
    if target not in text:
        return False
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return True  # Cannot establish that the remaining reference is unrelated.
    return any(
        isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
        and isinstance(node.value, (ast.Name, ast.Attribute))
        and ast.unparse(node.value) == target
        for node in ast.walk(tree)
    )


def _draft(root: Path, raw: str, *, commit: str | None = None, message: str = "",
           source: str = "", failure: str = "") -> dict[str, Any] | None:
    signals = _signals(message)
    production = []
    tests = set()
    for name, added, removed, patch in _files(raw):
        path = PurePosixPath(name)
        if is_test_path(name) and path.suffix.lower() in _EXTENSIONS:
            tests.add(re.sub(r"^(?:test|spec)[_.-]?|[_.-]?(?:tests?|spec)$", "", path.stem.lower()))
        elif removed and _production_path(name):
            current = root / name
            if source in {"staged", "commit"} or (
                current.resolve() == current and current.is_file() and current.stat().st_size <= MAX_SCAN_BYTES
            ):
                production.append((name, added, removed, patch))
    primary = ""
    best: Mistake | None = None
    tied = False
    for name, added, removed, patch in production:
        paired = PurePosixPath(name).stem.lower() in tests
        if not signals and not source and not paired:
            continue
        minimum = 80 if not signals and not source else 70
        blobs = re.search(r"(?m)^index ([0-9a-f]+)\.\.([0-9a-f]+)(?: (\d+))?$", patch)
        if not blobs or (blobs[3] and not blobs[3].startswith("100")):
            continue
        data = None
        redact = batch_redactor()
        for old, new, span in _edits(patch, redact):
            candidate = analyze_replacement(old, new, redact=redact)
            if not candidate or candidate.specificity < minimum or (best and candidate.specificity < best.specificity):
                continue
            if data is None:
                if source == "staged" or commit:
                    data = read_blob(root, blobs[2])
                else:
                    data = (root / name).read_bytes()
                # Historical lessons must still apply to the current file.
                snapshots = [data]
                if not source:
                    snapshots.append((root / name).read_bytes())
                texts = [snapshot.decode("utf-8", errors="replace") for snapshot in snapshots]
            if any(_still_present(name, text, candidate) for text in texts):
                continue
            if best and candidate.specificity == best.specificity:
                if (name, candidate.regex) != (primary, best.regex):
                    tied = True
                continue
            best, tied = candidate, False
            primary = name
            digest = sha256(data).hexdigest()
            bad_blob, good_blob = blobs[1], blobs[2]
            bad_span = span
            linked_test = paired
            change = {"file": name, "added": added, "removed": removed}
    if not best or tied:
        return None
    if linked_test:
        signals.append("paired_test")
    # Free-form --test-failure is a symptom, never verification.
    evidence = commit[:12] if commit else f"{source} diff"
    subject = _summary(message.partition("\n")[0])
    reason = failure or subject or f"{best.kind} replacement"
    rule = f"Never use `{best.bad}` in {primary}; use `{best.good}` instead. Evidence: {evidence} ({reason})"
    confidence = best.specificity + 10 * len(set(signals) & {"revert", "paired_test"})
    return candidate_draft(
        source or "commit", commit or f"{bad_blob}:{digest}", best.regex,
        commit=commit, bad_blob=bad_blob, good_blob=good_blob, bad_span=bad_span,
        title=f"Never use `{best.bad}` in {primary}", prevention_rule=rule,
        symptom=failure or f"Used `{best.bad}` instead of `{best.good}`.",
        scope=[primary], anchors=[{"file": primary, "sha256": digest}],
        changes=[change], signals=signals, specificity=best.specificity,
        confidence=min(100, confidence), kind=best.kind,
    )


def _show(root: Path, commit: str) -> str:
    return _git(root, "show", "--format=", "--no-show-signature", "--no-notes", *_PATCH, commit, "--")


def extract_pitfalls(
    workspace: Path | str, *, since: str | None = None, limit: int = 50,
    write_drafts: bool = False, dry_run: bool = False,
) -> dict[str, Any]:
    """Inspect up to limit recent non-merge commits. Only write advisory drafts when requested."""
    if type(limit) is not int or not 1 <= limit <= MAX_COMMITS:
        raise ValueError(f"--limit must be between 1 and {MAX_COMMITS}.")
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
    written = capture(root, drafts, False)[1] if not preview else 0
    return {"scanned": len(fields) // 2, "drafts": drafts, "dry_run": preview,
            "draft_file": f".repobrain/{DRAFTS_FILENAME}", "written": written}


def diff_candidate(
    workspace: Path | str, *, from_diff: str | None = None, from_commit: str | None = None,
    test_failure: str | None = None,
) -> dict[str, Any]:
    """Inspect the selected change without modifying either store."""
    if (from_diff is None) == (from_commit is None):
        raise ValueError("Select exactly one of --from-diff staged|working or --from-commit SHA.")
    root = _workspace(workspace)
    failure = _summary(test_failure or "")
    if test_failure and "\n" in test_failure:
        # Preserve a bounded identifier, never a pasted log or traceback.
        reports = parse_test_failures(test_failure)
        failure = _summary(f"{reports[0]['test_id']} {reports[0]['error_type']}") if len(reports) == 1 else ""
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
        raise ValueError("No concrete production correction found in this change.")
    return draft


def log_mistake(
    workspace: Path | str, *, from_diff: str | None = None, from_commit: str | None = None,
    test_failure: str | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    """Capture an advisory draft without changing confirmed pitfalls."""
    root = _workspace_root(workspace)
    draft = diff_candidate(root, from_diff=from_diff, from_commit=from_commit, test_failure=test_failure)
    (recorded,), written = capture(root, [draft], dry_run)
    return {**recorded, "draft": recorded, "dry_run": dry_run, "source": f".repobrain/{DRAFTS_FILENAME}",
            "recurrence_count": recorded["occurrence_count"],
            "recording": {"action": "preview" if dry_run else "created" if written else "duplicate"}}
