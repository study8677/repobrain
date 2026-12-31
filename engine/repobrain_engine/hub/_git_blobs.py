"""Read immutable Git objects in bounded batches, without passing paths through stdin."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Literal, overload

from ._utils import redact_secrets, run_git

BATCH_BYTES = 8 * 1024 * 1024
BATCH_FILES = 128


@overload
def git_blobs(root: Path, oids: list[str], *, sizes: Literal[True]) -> dict[str, int]: ...


@overload
def git_blobs(root: Path, oids: list[str], *, sizes: Literal[False] = False) -> dict[str, bytes]: ...


def git_blobs(root: Path, oids: list[str], *, sizes: bool = False) -> dict[str, int] | dict[str, bytes]:
    """Require an exact response for each full SHA-1 or SHA-256 object ID."""
    if not oids:
        return {}
    if not all(re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid) for oid in oids):
        raise ValueError("Invalid Git object ID.")
    try:
        result = run_git(
            ["cat-file", "--batch-check" if sizes else "--batch"], cwd=root, binary=True,
            input_bytes=("\n".join(oids) + "\n").encode("ascii"),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("git cat-file timed out while reading blobs.") from exc
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(redact_secrets(f"git cat-file failed: {detail}"))

    data = result.stdout
    pos = 0
    objects = {}
    for oid in oids:
        end = data.find(b"\n", pos)
        fields = data[pos:end].split()
        if (end < 0 or len(fields) != 3 or fields[:2] != [oid.encode("ascii"), b"blob"]
                or not fields[2].isdigit()):
            raise ValueError(f"Missing or invalid git cat-file response for {oid}.")
        size = int(fields[2])
        pos = end + 1
        if sizes:
            objects[oid] = size
        else:
            end = pos + size
            if data[end:end + 1] != b"\n":
                raise ValueError(f"Truncated git cat-file blob for {oid}.")
            objects[oid] = data[pos:end]
            pos = end + 1
    if pos != len(data):
        raise ValueError("Unexpected trailing git cat-file output.")
    return objects
