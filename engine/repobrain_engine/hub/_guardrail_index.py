"""Read staged guardrail inputs without resolving paths through the working tree."""
from __future__ import annotations

import subprocess
from bisect import bisect_left
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from ._git_blobs import BATCH_BYTES, BATCH_FILES, git_blobs
from ._utils import redact_secrets, run_git, should_skip_dir

MAX_SCAN_BYTES = 2_000_000


class StagedFiles:
    def __init__(self, root: Path, targets: Sequence[str | Path] | None):
        self.root = root
        prefixes = []
        for target in targets or []:
            path = Path(target)
            if path.is_absolute():
                path = path.relative_to(root)
            if ".." in path.parts or not str(target):
                raise ValueError(f"Invalid staged target: {target!r}")
            prefixes.append(PurePosixPath(path.as_posix()))

        names = self._paths(["diff", "--cached", "--name-only", "--diff-filter=ACMR", "--relative"])
        # Index modes distinguish regular files from symlinks and submodules,
        # even when the working copy was replaced or removed after git add.
        entries = self._paths(["ls-files", "--stage"])
        self._oids = {}
        for entry in entries:
            if entry.startswith("100"):
                metadata, name = entry.split("\t", 1)
                _, oid, stage = metadata.split()
                if stage == "0":
                    self._oids[name] = oid
        self.paths: set[str] = set()
        for name in names:
            relative = PurePosixPath(name)
            if name not in self._oids or any(should_skip_dir(p) for p in relative.parts[:-1]):
                continue
            if not prefixes or any(relative.is_relative_to(prefix) for prefix in prefixes):
                self.paths.add(name)
        self._ordered = sorted(self.paths)
        self._sizes: dict[str, int] = {}
        self._blobs: dict[str, bytes] = {}

    def _git(self, args: list[str]) -> bytes:
        try:
            result = run_git(args, cwd=self.root, binary=True)
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"git {args[0]} timed out while reading the index.") from exc
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(redact_secrets(f"git {args[0]} failed: {detail}"))
        return result.stdout

    def _paths(self, args: list[str]) -> list[str]:
        # Never substitute a replacement character and accidentally read a different file.
        output = self._git([*args, "-z", "--", "."])
        try:
            return output.decode("utf-8").split("\0")
        except UnicodeDecodeError as exc:
            raise ValueError("Cannot enforce staged guardrails on non-UTF-8 Git paths.") from exc

    def size(self, path: str) -> int:
        if path not in self._oids:
            return int(self._git(["cat-file", "-s", f":./{path}"]))
        oid = self._oids[path]
        if oid not in self._sizes:
            # The scanner walks in path order. Bound lookahead even on a clean
            # index when a caller explicitly samples tracked entries.
            if not self._ordered:
                self._ordered = sorted(self._oids)
            start = bisect_left(self._ordered, path)
            names = self._ordered[start:start + BATCH_FILES]
            if not names or names[0] != path:
                names = [path]
            oids = dict.fromkeys(self._oids[name] for name in names)
            self._sizes.update(git_blobs(self.root, list(oids), sizes=True))
        return self._sizes[oid]

    def read(self, path: str, *, limit: int = MAX_SCAN_BYTES) -> bytes:
        if path not in self._oids:
            # Freshness anchors may reference non-regular or missing entries.
            return self._git(["show", "--no-textconv", f":./{path}"])
        oid = self._oids[path]
        if oid not in self._blobs:
            oids = {oid: None}
            if path in self.paths or oid in self._sizes:
                remaining = BATCH_BYTES - self.size(path)
                start = bisect_left(self._ordered, path) + 1
                for name in self._ordered[start:start + BATCH_FILES - 1]:
                    other = self._oids[name]
                    size = self._sizes.get(other)
                    if size is None:
                        break
                    if size > limit or other in oids:
                        continue
                    if size > remaining:
                        break
                    oids[other] = None
                    remaining -= size
            self._blobs = git_blobs(self.root, list(oids))
        return self._blobs[oid]
