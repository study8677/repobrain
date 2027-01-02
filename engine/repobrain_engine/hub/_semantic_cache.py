"""Refresh-local semantics and optional source-free grouping metadata."""
from __future__ import annotations

import ast
import hashlib
import json
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from repobrain_engine import __version__

if TYPE_CHECKING:
    from .language_adapters import FileSemantics

# Bump for changes to adapter output, classification or extraction inputs.
# 2: JS/TS entry-point guards are matched on identifier boundaries, which changes
#    the recorded `is_entrypoint` flags and `entrypoints` of unchanged files.
# 3: JS/TS declarations inside comments and template text are excluded.
# 4: Go generic declarations and receiver names are included in symbol metadata.
# 5: Go declarations with a tab after `func` or `type` are included.
_SEMANTIC_SCHEMA_VERSION = 5
SEMANTIC_VERSION = f"{_SEMANTIC_SCHEMA_VERSION}:{__version__}:{sys.version}"
_FILENAME = "semantic_cache.json"


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _encode(data: object) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


@dataclass
class CachedFile:
    checksum: str
    item: FileSemantics
    header_lines: list[int] | None = None

    def for_graph(self, content: str) -> FileSemantics | None:
        """Reconstruct Python symbol signatures from the verified checkout."""
        if self.header_lines is None:
            return None
        lines = content.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        symbols = []
        for symbol, count in zip(self.item.symbols, self.header_lines, strict=True):
            start = symbol.line - 1
            signature = "\n".join(lines[start:start + count])
            symbols.append(symbol.model_copy(update={"signature": signature}))
        return self.item.model_copy(update={"symbols": symbols})

    def metadata(self) -> list:
        # Never persist raw signatures, fallback source previews or docstrings.
        # Python signatures are complete parser-aligned lines. Retain their
        # lengths and graph attributes only when bases are simple identifiers.
        item = self.item
        counts = self.header_lines
        if (item.adapter_name == "python" and item.signature_summary and not item.parse_error
                and all(s.line and s.signature and all(base.isidentifier() for base in s.bases)
                        for s in item.symbols)):
            counts = [s.signature.count("\n") + 1 for s in item.symbols]
        fields = {"name", "kind"}
        if counts is not None:
            fields.update({"line", "qualified_name", "bases", "is_entrypoint"})
        row = item.model_dump(exclude_defaults=True, include={
            "rel_path": True, "adapter_name": True, "language": True, "imports": True,
            "package_identity": True, "module_name": True, "provided_modules": True,
            "is_test_file": True, "test_targets": True, "symbols": {"__all__": fields},
            "entrypoints": True,
        })
        return [self.checksum, row, counts]


@dataclass
class SemanticCache:
    root: Path
    files: dict[str, CachedFile] = field(default_factory=dict)
    spans: dict[str, tuple[str, list[tuple[int, int, str, int]]]] = field(default_factory=dict)


current_cache: ContextVar[SemanticCache | None] = ContextVar("semantic_cache", default=None)


@contextmanager
def semantic_scope(root: Path) -> Iterator[SemanticCache]:
    """Share results with asyncio.to_thread workers, never with other refreshes."""
    cache = SemanticCache(root)
    token = current_cache.set(cache)
    try:
        yield cache
    finally:
        current_cache.reset(token)


def function_spans(tree: ast.Module) -> list[tuple[int, int, str, int]]:
    """Only statement containers can contain another function declaration."""
    spans = []
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            first = min((d.lineno for d in node.decorator_list), default=node.lineno)
            spans.append((first, node.end_lineno or node.lineno, node.name, node.lineno))
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.stmt, ast.ExceptHandler, ast.match_case)):
                stack.append(child)
    return spans


class WorkspaceSnapshot(dict):
    """Keep acceleration data out of the public snapshot and recovery digest."""

    def __init__(self, data: Mapping, *, root: Path | None = None):
        super().__init__(data)
        self.root = root
        self.version = SEMANTIC_VERSION
        self.files: dict[str, CachedFile] = {}

    def save_cache(self, root: Path) -> None:
        from ._utils import batch_redactor
        from .storage import atomic_write_text

        redact = batch_redactor()
        rows = []
        for record in self.files.values():
            if record.item.adapter_name == "tree-sitter":
                # The installed grammar can change independently of RepoBrain.
                continue
            row = record.metadata()
            encoded = _encode(row)
            # Escaping can obscure a configured credential. Cache only records
            # whose values are visible verbatim to the shared redactor.
            if "\\" not in encoded and redact(encoded) == encoded:
                rows.append(row)
        data = {"version": self.version, "digest": digest(_encode(rows)), "records": rows}
        atomic_write_text(root / _FILENAME, _encode(data) + "\n")

    def reuse(self, cache: SemanticCache, hashes: dict[str, str]) -> None:
        """Import only matching blobs. The adapter also checks actual checkout bytes."""
        if self.version != SEMANTIC_VERSION:
            return
        records = self.files if self.root is None else self._read_cache()
        old = self.get("file_hashes", {})
        for path, record in records.items():
            if path in hashes and hashes[path] == old.get(path):
                cache.files.setdefault(path, record)

    def _read_cache(self) -> dict[str, CachedFile]:
        from .language_adapters import FileSemantics

        path = self.root / _FILENAME
        if path.is_symlink():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != SEMANTIC_VERSION:
                return {}
            rows = data["records"]
            if not isinstance(rows, list) or digest(_encode(rows)) != data["digest"]:
                return {}
            files = {}
            for checksum, fields, counts in rows:
                item = FileSemantics.model_validate(fields, strict=True)
                if counts is not None and (
                    not isinstance(counts, list) or len(counts) != len(item.symbols)
                    or not all(type(n) is int and n > 0 for n in counts)
                    or not all(symbol.line for symbol in item.symbols)
                ):
                    return {}
                files[item.rel_path] = CachedFile(checksum, item, counts)
            return files
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            # An absent or corrupt optional cache requires fresh source analysis.
            return {}
