"""Shared semantic analysis entrypoints for hub graphing and grouping."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from repobrain_engine.hub._constants import SKIP_DIRS, SOURCE_CODE_EXTS
from repobrain_engine.hub._semantic_cache import CachedFile, current_cache, digest
from repobrain_engine.hub._utils import MAX_SOURCE_BYTES, read_source_bytes
from repobrain_engine.hub.language_adapters import FileSemantics, get_language_adapter
from repobrain_engine.hub.language_adapters.go_adapter import GoLanguageAdapter


class SemanticIndex(BaseModel):
    """Collection of analyzed source-file semantics.

    Args:
        files: Semantic records for analyzed source files.
    """

    files: list[FileSemantics] = Field(
        default_factory=list,
        description="Semantic records for analyzed source files.",
    )

    def by_rel_path(self) -> dict[str, FileSemantics]:
        """Index semantic records by relative path."""
        return {item.rel_path: item for item in self.files}


def analyze_source_file(
    workspace: Path,
    abs_path: Path,
    *,
    rel_path: str | None = None,
    content: str | None = None,
    purpose: Literal["full", "grouping", "graph"] = "full",
) -> FileSemantics:
    """Analyze one source file using the registered language adapter.

    Args:
        workspace: Workspace root directory.
        abs_path: Absolute path to the source file.
        rel_path: Optional workspace-relative path.
        content: Optional decoded file contents.
        purpose: Internal consumers may use only the fields needed for grouping or graphing.

    Returns:
        Language-neutral semantic analysis result.

    Raises:
        OSError: If the file cannot be read and ``content`` is not provided.
    """
    adapter = get_language_adapter(abs_path)
    resolved_rel_path = rel_path or abs_path.relative_to(workspace).as_posix()
    if content is None:
        raw = read_source_bytes(workspace, abs_path, MAX_SOURCE_BYTES)
        if raw is None:
            raise ValueError(f"Ineligible semantic input: {resolved_rel_path}")
        content = raw.decode("utf-8")
    cache = current_cache.get()
    if cache is not None and cache.root != workspace:
        cache = None
    if cache is not None:
        checksum = digest(content)
        cached = cache.files.get(resolved_rel_path)
        if (cached and cached.checksum == checksum and cached.item.adapter_name == adapter.name
                and (not isinstance(adapter, GoLanguageAdapter)
                     or cached.item.package_identity == adapter.package_identity(workspace, abs_path, resolved_rel_path))):
            if cached.item.signature_summary or purpose == "grouping":
                return cached.item
            if purpose == "graph" and (graph_item := cached.for_graph(content)) is not None:
                return graph_item
    # Python and Go also have direct callers and handle the signature at
    # their parser boundaries. Strip it exactly once for every adapter.
    if adapter.name not in {"python", "go"}:
        content = content.removeprefix("\ufeff")
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    item = adapter.analyze(workspace, abs_path, resolved_rel_path, content)
    if cache is not None:
        cache.files[resolved_rel_path] = CachedFile(checksum, item)
    return item


def build_semantic_index(
    root: Path,
    *,
    candidate_rel_paths: list[str] | None = None,
    max_files: int | None = None,
    skip_dirs: set[str] | None = None,
    graph_only: bool = False,
) -> SemanticIndex:
    """Analyze a set of workspace source files into a shared semantic index.

    Args:
        root: Workspace root directory.
        candidate_rel_paths: Optional explicit file list to analyze.
        max_files: Optional hard limit on analyzed files.
        skip_dirs: Optional extra directory names to skip during walking.
        graph_only: Allow graph records without prompt summaries.

    Returns:
        Semantic index for the analyzed files. Individual file failures
        degrade through adapters rather than raising.
    """
    files: list[FileSemantics] = []
    count = 0

    for abs_path, rel_path in iter_semantic_candidates(
        root=root,
        candidate_rel_paths=candidate_rel_paths,
        skip_dirs=skip_dirs,
    ):
        try:
            raw = read_source_bytes(root, abs_path, MAX_SOURCE_BYTES)
            if raw is None:
                continue
            files.append(analyze_source_file(
                root, abs_path, rel_path=rel_path, content=raw.decode("utf-8"),
                purpose="graph" if graph_only else "full",
            ))
        except OSError:
            continue
        count += 1
        if max_files is not None and count >= max_files:
            break

    return SemanticIndex(files=files)


def iter_semantic_candidates(
    root: Path,
    *,
    candidate_rel_paths: list[str] | None = None,
    skip_dirs: set[str] | None = None,
) -> list[tuple[Path, str]]:
    """Return source files eligible for semantic analysis.

    Args:
        root: Workspace root directory.
        candidate_rel_paths: Optional explicit file list to analyze.
        skip_dirs: Optional extra directory names to skip during walking.

    Returns:
        Stable list of ``(abs_path, rel_path)`` tuples for analyzable files.
    """
    if candidate_rel_paths is not None:
        candidates: list[tuple[Path, str]] = []
        for rel_path in sorted(candidate_rel_paths):
            abs_path = root / rel_path
            if not abs_path.is_file():
                continue
            if abs_path.suffix.lower() not in SOURCE_CODE_EXTS:
                continue
            candidates.append((abs_path, rel_path))
        return candidates

    skip = set(SKIP_DIRS)
    skip.update(skip_dirs or set())
    candidates = []
    for dirpath_str, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            dirname
            for dirname in dirnames
            if dirname not in skip and not dirname.startswith(".")
        ]
        for filename in filenames:
            abs_path = Path(dirpath_str) / filename
            if abs_path.suffix.lower() not in SOURCE_CODE_EXTS:
                continue
            try:
                rel_path = abs_path.relative_to(root).as_posix()
            except ValueError:
                continue
            candidates.append((abs_path, rel_path))
    return sorted(candidates, key=lambda item: item[1])
