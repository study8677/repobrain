"""Hold located relationships separately from unmaterialized lexical hits."""

from __future__ import annotations

from dataclasses import dataclass, field

from ._utils import redact_secrets
from .context_index import Checkout


def source_item(repo: Checkout, path: str, start: int, end: int, kind: str) -> dict:
    lines = repo.lines(path)
    end = min(end, len(lines))
    if not 1 <= start <= end:
        raise ValueError("Invalid evidence line range. Query the current checkout again.")
    return {
        "repo": repo.name,
        "path": path,
        "lines": [start, end],
        "kind": kind,
        "ref": repo.reference(path, start, end),
        "text": redact_secrets("\n".join(lines[start - 1 : end])),
    }


@dataclass
class EvidenceSet:
    items: list[dict] = field(default_factory=list)
    links: list[dict] = field(default_factory=list)
    effects: list[dict] = field(default_factory=list)
    claims: list[dict] = field(default_factory=list)
    tail: list[tuple[Checkout, str, int]] = field(default_factory=list)
    edge_limit: bool = False
    more_depth: bool = False

    def __len__(self) -> int:
        return len(self.items) + len(self.tail)

    def row(self, index: int) -> dict:
        """Hash and redact literal snippets only when a page can use them."""
        if index < len(self.items):
            return self.items[index]
        checkout, path, line = self.tail[index - len(self.items)]
        return source_item(checkout, path, line, line + 2, "source")
