"""Read staged guardrail inputs without resolving paths through the working tree."""
from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from ._utils import redact_secrets, run_git, should_skip_dir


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
        regular = {entry.split("\t", 1)[1] for entry in entries if entry.startswith("100")}
        self.paths: set[str] = set()
        for name in names:
            relative = PurePosixPath(name)
            if name not in regular or any(should_skip_dir(p) for p in relative.parts[:-1]):
                continue
            if not prefixes or any(relative.is_relative_to(prefix) for prefix in prefixes):
                self.paths.add(name)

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
        return int(self._git(["cat-file", "-s", f":./{path}"]))

    def read(self, path: str) -> bytes:
        return self._git(["show", "--no-textconv", f":./{path}"])
