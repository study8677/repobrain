"""Static contract locations in committed snapshots and a live checkout overlay."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ._constants import SKIP_DIRS, SOURCE_CODE_EXTS
from ._utils import (
    MAX_SOURCE_BYTES,
    batch_redactor,
    linked_directory,
    read_source_bytes,
    redact_secrets,
    run_git,
    worktree_is_dirty,
)
from .context_extraction import EVENT_SCOPE_FIELDS
from .context_relations import extract_relations
from .storage import control_root, use_knowledge_root
from .versions import workspace_head

# Bump whenever extraction semantics change, including previously empty results.
_INDEX_VERSION = 20
_MAX_BYTES = MAX_SOURCE_BYTES
_EXTENSIONS = SOURCE_CODE_EXTS | {
    ".proto",
    ".vue",  # Text-only evidence; excluded from static relation extraction (_EXTS).
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".kts",
    ".graphql",
}
_TEXT = _EXTENSIONS | {".md", ".toml", ".sql", ".yaml", ".yml", ".json", ".gradle"}
_EXCLUDED = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "composer.lock"}
_PRIVATE = re.compile(
    r"(?i)(^|[._-])(secrets?|credentials?|passwd|passwords?|private[_-]?key)([._-]|$)"
)


def eligible(path: str) -> bool:
    """Only ordinary source, docs and configuration under a selected Git root."""
    rel = PurePosixPath(path)
    return (
        not rel.is_absolute()
        and "\\" not in path
        and ":" not in path
        and not any(
            x.startswith(".") or x in SKIP_DIRS or _PRIVATE.search(x) for x in rel.parts
        )
        and rel.name not in _EXCLUDED
        and (
            rel.suffix.lower() in _TEXT
            or rel.name in {"Dockerfile", "Makefile", "go.mod"}
        )
    )


def read_source(root: Path, path: str) -> str | None:
    """Skip binary, oversized, deleted and linked entries. Never follow nested roots."""
    if not eligible(path):
        return None
    file = root / path
    try:
        parent = root
        for part in file.relative_to(root).parts[:-1]:
            parent /= part
            if linked_directory(parent) or (parent / ".git").exists():
                return None
        raw = read_source_bytes(root, file, _MAX_BYTES)
    except (FileNotFoundError, NotADirectoryError):
        return None
    if raw is None:
        return None
    # Fact inputs must match module_grouping's decoded content, including a BOM.
    # Only strip the signature when parsing contracts or displaying evidence.
    return raw.decode("utf-8", errors="replace")


def _extract(path: str, text: str) -> list[dict]:
    # Evidence is read by splitlines(), which also breaks at form feeds and Unicode
    # separators. Number contracts by the same lines.
    text = "\n".join(text.splitlines())
    # A topic or endpoint can itself contain credentials. Never index a redacted key.
    records = extract_relations(path, text)
    if not records:
        return []
    redact = batch_redactor()
    return [
        item for item in records
        if all(redact(v) == v for v in item.values() if isinstance(v, str))
    ]


def _valid_record(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    return (
        row.get("kind") in ("http", "rpc", "event")
        and row.get("role") in ("client", "server", "publisher", "subscriber")
        and isinstance(row.get("key"), str)
        and bool(row["key"])
        and all(isinstance(row.get(k, ""), str) for k in ("symbol", "scope", *EVENT_SCOPE_FIELDS))
        and all(type(row.get(k, 1)) is int for k in ("line", "end", "owner"))
        and 1 <= row.get("line", 0) <= row.get("end", 0)
        and row.get("owner", 1) >= 1
    )


def build_context_index(
    workspace: Path, hashes: dict[str, str], previous: Mapping[str, object] | None
) -> dict:
    """Cache only contract metadata, reusing unchanged Git blobs including empty hits."""
    old = (previous or {}).get("context_index", {})
    reusable = isinstance(old, dict) and old.get("version") == _INDEX_VERSION
    blobs = (previous or {}).get("file_hashes", {}) if reusable else {}
    records = {}
    for path, blob in hashes.items():
        if not eligible(path) or PurePosixPath(path).suffix.lower() not in _EXTENSIONS:
            continue
        if blobs.get(path) == blob:
            entries = old["records"].get(path, [])
        else:
            text = read_source(workspace, path)
            entries = _extract(path, text) if text else []
        if entries:
            records[path] = entries
    return {"version": _INDEX_VERSION, "records": records}


def _git(root: Path, *args: str, allow_empty: bool = False) -> str:
    proc = run_git(args, cwd=root, timeout=30)
    if proc.returncode and not (
        allow_empty and proc.returncode == 1 and not proc.stderr
    ):
        raise RuntimeError(
            redact_secrets(proc.stderr.strip() or f"git {args[0]} failed")
        )
    return proc.stdout


def _background(
    root: Path, head: str, *, analysis: bool = False, pinned: Path | None = None,
) -> tuple[dict, bool]:
    from .generation_snapshot import GROUPING_VERSION
    from .refresh_lifecycle import (
        RECOVERY_SCHEMA_VERSION,
        load_baseline,
        read_json_object,
    )
    from .versions import context_pointer

    pointer = context_pointer(root, head)
    if pinned is not None:
        if pinned.parent != control_root(root) / "generations":
            raise ValueError("Invalid pinned generation.")
        from .versions import _saved_pointers, is_ancestor

        pointer = next((p for p in _saved_pointers(root) if p["generation"] == pinned.name), None)
        if pointer is None or not is_ancestor(root, str(pointer.get("head_sha", "")), head):
            raise ValueError("Pinned knowledge no longer belongs to this history.")
    if not pointer:
        return {}, False
    directory = control_root(root) / "generations" / pointer["generation"]
    if (
        directory.is_symlink()
        or directory.parent.is_symlink()
        or any(
            (directory / entry).is_symlink()
            for entry in ("snapshot.json", "refresh_config.json", "status.json")
        )
    ):
        raise ValueError("Linked knowledge generations cannot be queried")
    with use_knowledge_root(directory):
        prior = read_json_object(directory / "refresh_config.json")
        scan_only = bool(prior and prior.get("scan_only"))
        # Structural evidence can use either generation type without provider settings.
        config = {
            "schema_version": RECOVERY_SCHEMA_VERSION,
            "grouping_version": GROUPING_VERSION,
            "fingerprint": "",
            "scan_only": scan_only,
        }
        checked, snapshot = load_baseline(
            root, config, pointer=pointer, check_fingerprint=False
        )
        if checked is None or snapshot is None:
            raise ValueError(
                "Incompatible knowledge generation. Refresh this repository."
            )
        if analysis:
            status = read_json_object(directory / "status.json") or {}
            if "facts_digest" in snapshot or status.get("stages", {}).get("facts") == "success":
                from .group_facts import read_facts_index

                try:
                    snapshot["_facts"] = read_facts_index(directory, snapshot)
                except (OSError, ValueError):
                    # The structural index can still be read. Report the missing
                    # model coverage separately and never load old Markdown here.
                    snapshot["_facts_invalid"] = True
        return snapshot, scan_only


class _MatchedSources(MutableMapping[str, list[str]]):
    """Keep search hits compact. Ranking borrows one file's lines at a time."""

    def __init__(self) -> None:
        self._sources: dict[str, bytes | list[str]] = {}

    def add(self, path: str, text: str) -> None:
        self._sources[path] = text.encode("utf-8")

    def __getitem__(self, path: str) -> list[str]:
        source = self._sources[path]
        if isinstance(source, list):
            return source
        lines = source.decode("utf-8").splitlines()
        if lines:
            lines[0] = lines[0].removeprefix("\ufeff")
        return lines

    def __setitem__(self, path: str, lines: list[str]) -> None:
        self._sources[path] = lines

    def __delitem__(self, path: str) -> None:
        del self._sources[path]

    def __contains__(self, path: object) -> bool:
        return path in self._sources

    def __iter__(self) -> Iterator[str]:
        return iter(self._sources)

    def __len__(self) -> int:
        return len(self._sources)


@dataclass
class Checkout:
    name: str
    root: Path
    head: str
    files: set[str]
    dirty: bool
    snapshot: dict
    scan_only: bool
    records: list[dict] = field(default_factory=list)
    matches: MutableMapping[str, list[str]] = field(default_factory=dict)
    skipped: int = 0
    digests: dict[str, str] = field(default_factory=dict)
    cached_rows: dict[str, list[dict]] = field(default_factory=dict)
    changed: set[str] = field(default_factory=set)
    analysis: str = "absent"
    rejected_claims: int = 0
    _bom_paths: set[str] = field(default_factory=set, init=False)

    def metadata(self) -> dict:
        base = self.snapshot.get("head_sha")
        return {
            "id": self.name,
            "head": self.head,
            "knowledge_head": base,
            "state": "source_only"
            if not base
            else "indexed"
            if base == self.head
            else "ancestor",
            "dirty": self.dirty,
            "scan_only": self.scan_only,
            "skipped": self.skipped,
        }

    def lines(self, path: str) -> list[str]:
        if path not in self.files:
            raise ValueError("Path outside the eligible checkout files")
        if path not in self.matches:
            text = read_source(self.root, path)
            if text is None:
                raise ValueError(f"Source unavailable or excluded: {path}")
            self.matches[path] = text.splitlines()
        # Pin expanded lines for evidence and identity checks. Lazy reads and
        # fact lookups may supply unnormalized lists directly.
        lines = self.matches[path]
        if lines and lines[0].startswith("\ufeff") and path not in self._bom_paths:
            self._bom_paths.add(path)
            lines[0] = lines[0][1:]
        self.matches[path] = lines
        return lines

    def _original_lines(self, path: str) -> list[str]:
        lines = self.lines(path)
        if path in self._bom_paths:
            lines = lines.copy()
            lines[0] = "\ufeff" + lines[0]
        return lines

    def reference(self, path: str, start: int, end: int) -> str:
        """Bind a stateless location to a checkout, a commit and current file contents."""
        prefix = f"{self.name}:{path}:{start}:{end}"
        if path not in self.digests:
            self.digests[path] = hashlib.sha256(
                "\n".join(self._original_lines(path)).encode()
            ).hexdigest()
        value = "\0".join([str(self.root), self.head, prefix, self.digests[path]])
        return prefix + ":" + hashlib.sha256(value.encode()).hexdigest()[:24]

    def verify_contracts(self, path: str) -> None:
        """A cached location can select a file but cannot override current source."""
        rows = self.cached_rows.pop(path, None)
        if rows is not None and _extract(path, "\n".join(self._original_lines(path))) != rows:
            raise ValueError(
                f"Contract index disagrees with source in {path}. Refresh the checkout."
            )

    def verify(self) -> None:
        if workspace_head(self.root) != self.head:
            raise ValueError("HEAD changed during query. Retry.")
        for path in self.digests:
            lines = self._original_lines(path)
            now = read_source(self.root, path)
            if now is None or now.splitlines() != lines:
                raise ValueError(f"Source changed during query: {path}. Retry.")


def matching_paths(root: Path, terms: list[str]) -> set[str]:
    """One native literal union search per batch, never a subprocess per file."""
    if not terms:
        return set()
    args = [
        "-c", "submodule.recurse=false", "grep", "--no-textconv", "-l", "-z",
        "-I", "-F", "-i", "--untracked", "--exclude-standard",
    ]
    for term in terms:
        args.extend(["-e", term])
    return set(_git(root, *args, "--", ".", ":(exclude).repobrain/**",
                    allow_empty=True).split("\0")) - {""}


def load_checkout(
    name: str, root: Path, terms: list[str], *, expanding: bool = False,
    analysis: bool = False, pinned: Path | None = None,
) -> Checkout:
    """Reuse the selected snapshot only for files unchanged since its commit."""
    from .project_scope import validate_checkout

    validate_checkout(root)
    head = workspace_head(root)
    if not head:
        raise ValueError("No readable Git HEAD. Commit the repository first.")
    if analysis:
        snapshot, scan_only = _background(root, head, analysis=True, pinned=pinned)
    else:
        snapshot, scan_only = _background(root, head)
    files = set(
        _git(
            root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"
        ).split("\0")
    )
    files = {p for p in files if p and eligible(p)}
    matches = _MatchedSources()
    repo = Checkout(
        name, root, head, files, worktree_is_dirty(root), snapshot, scan_only, matches=matches
    )
    if snapshot.get("_facts_invalid"):
        repo.analysis = "invalid"
    elif "_facts" in snapshot:
        repo.analysis = "ready"
    elif snapshot:
        repo.analysis = "static" if scan_only else "legacy"
    if expanding and not analysis:
        return repo
    # Status describes the index and worktree separately; the net diff below
    # still determines which cached evidence differs from the working source.
    paths = ["--", ".", ":(exclude).repobrain/**"]
    changed = set(
        _git(root, "diff", "--no-renames", "--name-only", "-z", "HEAD", *paths).split(
            "\0"
        )
    )
    changed.update(
        _git(root, "ls-files", "-z", "--others", "--exclude-standard", *paths).split(
            "\0"
        )
    )
    changed.discard("")

    cache = snapshot.get("context_index", {})
    if not isinstance(cache, dict):
        raise ValueError("Invalid context index")  # noqa: TRY004 - corrupt snapshot data
    cached = cache.get("version") == _INDEX_VERSION
    if cached and (
        not isinstance(cache.get("records"), dict)
        or not isinstance(snapshot.get("file_hashes"), dict)
    ):
        raise ValueError("Damaged context index")
    invalid = set(changed)
    if (cached or (analysis and snapshot)) and snapshot["head_sha"] != head:
        invalid.update(
            _git(
                root,
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                snapshot["head_sha"],
                head,
                *paths,
            ).split("\0")
        )

    repo.changed = {p for p in invalid if p and eligible(p)}
    if expanding:
        return repo

    hits = matching_paths(root, terms)
    for path in sorted(files):
        known = cached and path not in invalid and path in snapshot["file_hashes"]
        if known:
            rows = cache["records"].get(path, [])
            if not isinstance(rows, list) or not all(map(_valid_record, rows)):
                raise ValueError(f"Invalid contract records for {path}")
            if rows:
                repo.cached_rows[path] = rows
                repo.records.extend(dict(r, repo=name, path=path) for r in rows)
        analyze = not known and PurePosixPath(path).suffix.lower() in _EXTENSIONS
        if path not in hits and not analyze:
            continue
        text = read_source(root, path)
        if text is None:
            repo.skipped += 1
            continue
        if path in hits:
            matches.add(path, text)
            if text.startswith("\ufeff"):
                repo._bom_paths.add(path)
        if analyze:
            repo.records.extend(
                dict(r, repo=name, path=path) for r in _extract(path, text)
            )
    return repo
