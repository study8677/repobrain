"""Build review-only pitfall drafts from local Git subjects and per-file diff stats."""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from typing import Any

from . import living_knowledge as lk
from ._constants import SOURCE_CODE_EXTS
from ._utils import redact_secrets, run_git, should_skip_dir
from .fact_extraction import is_test_source
from .storage import atomic_write_text


DRAFTS_FILENAME = "pitfall_drafts.jsonl"
_FIX = re.compile(r"^(?:fix(?:es|ed)?|bug[ -]?fix|hotfix|revert)\b", re.IGNORECASE)
_TEST_DIRS = {"__tests__", "spec", "specs", "__specs__", "testdata",
              "fixtures", "testfixtures", "androidtest", "integrationtest", "e2e"}
_TEST_WORD = re.compile(r"(?:^|[._-])(?:tests?|specs?|conftest|e2e)(?:[._-]|$)", re.I)
_TEST_CLASS = re.compile(r"^(?:[Tt]est|[Ss]pec)[A-Z]|(?:Tests?|Specs?|TestCase|TestSuite|IT)$")


def _git(root: Path, *args: str) -> str:
    try:
        result = run_git(args, cwd=root)
    except TimeoutExpired:
        raise RuntimeError(f"git {args[0]} timed out.") from None
    if result.returncode:
        raise RuntimeError(redact_secrets(result.stderr.strip() or f"git {args[0]} failed."))
    return result.stdout


def _production_path(name: str) -> bool:
    path = PurePosixPath(name)
    if (not name.isprintable() or name != name.strip() or name.startswith("~") or name != redact_secrets(name)
            or path.is_absolute() or ".." in path.parts or any(ch in name for ch in "\\:*?\ufffd")
            or path.suffix.lower() not in SOURCE_CODE_EXTS):
        return False
    if any(should_skip_dir(part) or part.casefold() in _TEST_DIRS
           or part.casefold().endswith((".tests", ".test")) for part in path.parts[:-1]):
        return False
    return not (is_test_source(name, "") or _TEST_WORD.search(path.stem)
                or _TEST_CLASS.search(path.stem))


def _changes(root: Path, commit: str) -> list[dict[str, Any]]:
    # NUL framing preserves spaces and non-ASCII paths. Never execute external diff
    # helpers or include untrusted source snippets in the proposed lesson.
    stats = _git(root, "diff-tree", "--root", "-r", "--no-commit-id", "--numstat", "-z",
                 "--no-renames", "--no-ext-diff", "--no-textconv", "--diff-filter=AM", commit, "--")
    changes = []
    for row in stats.split("\0"):
        if not row:
            continue
        added, removed, name = row.split("\t", 2)
        if added == "-" or not _production_path(name):
            continue
        path = root / name
        if path.resolve() != path or not path.is_file() or path.stat().st_size > lk.MAX_SCAN_BYTES:
            continue
        if int(added) + int(removed):
            changes.append({"file": name, "added": int(added), "removed": int(removed)})
    return sorted(changes, key=lambda item: item["file"])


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
                    raise ValueError("Expected a draft with a string id.")
                if row["id"] in known:
                    raise ValueError("Duplicate draft id.")
                known.add(row["id"])
            except ValueError as exc:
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
    root = Path(workspace).expanduser().resolve()
    if _git(root, "rev-parse", "--is-inside-work-tree", "--show-prefix").strip() != "true":
        raise ValueError("Use the Git workspace root for pitfall extraction.")
    args = ["log", "--no-merges", "--no-show-signature", "--no-notes", "-z", "--format=%H%x00%s",
            f"--max-count={limit}"]
    if since is not None:
        if not since.strip():
            raise ValueError("--since requires a Git date.")
        args.append(f"--since={since}")
    fields = _git(root, *args, "HEAD", "--").split("\0")
    if fields.pop() or len(fields) % 2:
        raise RuntimeError("Unexpected Git log format.")
    drafts = []
    digests = {}
    for commit, subject in zip(fields[::2], fields[1::2]):
        if not _FIX.match(subject):
            continue
        changes = _changes(root, commit)
        if not changes:
            continue
        scope = [item["file"] for item in changes]
        anchors = []
        for name in scope:
            if name not in digests:
                digests[name] = lk.file_sha256(root / name)
            anchors.append({"file": name, "sha256": digests[name]})
        title = " ".join(redact_secrets(subject).split())[:300]
        symptom = re.sub(r"^(?:[^(\s:]+)(?:\([^)]*\))?!?[: ]+", "", title) or title
        primary = max(changes, key=lambda item: item["added"] + item["removed"])["file"]
        drafts.append({
            "id": f"git-{commit}", "status": "draft", "commit": commit,
            "title": title, "symptom": symptom,
            "prevention_rule": (
                f"Before changing {primary}, check for a recurrence of {symptom!r} "
                f"against commit {commit[:12]}."
            ),
            "scope": scope, "anchors": anchors, "changes": changes,
        })
    preview = dry_run or not write_drafts
    written = _append_drafts(root, drafts) if drafts and not preview else 0
    return {"scanned": len(fields) // 2, "drafts": drafts, "dry_run": preview,
            "draft_file": f".repobrain/{DRAFTS_FILENAME}", "written": written}
