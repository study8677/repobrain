"""Language adapter registry for shared semantic analysis."""
from __future__ import annotations

from pathlib import Path

from repobrain_engine.hub.language_adapters.base import (
    FileSemantics,
    LanguageAdapter,
    SemanticEdge,
    SignatureSummary,
    SymbolDef,
)
from repobrain_engine.hub.language_adapters.generic_adapter import (
    GenericLanguageAdapter,
)
from repobrain_engine.hub.language_adapters.go_adapter import GoLanguageAdapter
from repobrain_engine.hub.language_adapters.python_adapter import PythonLanguageAdapter
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
    is_treesitter_available,
)
from repobrain_engine.hub.language_adapters.typescript_adapter import (
    TypeScriptLanguageAdapter,
)

_GENERIC_ADAPTER = GenericLanguageAdapter()
_ADAPTERS: tuple[LanguageAdapter, ...] = (
    PythonLanguageAdapter(),
    GoLanguageAdapter(),
    TypeScriptLanguageAdapter(),
    *((TreeSitterLanguageAdapter(),) if is_treesitter_available() else ()),
)
_ADAPTER_BY_SUFFIX = {
    suffix: adapter
    for adapter in _ADAPTERS
    for suffix in adapter.supported_suffixes
}


def get_language_adapter(path: Path) -> LanguageAdapter:
    """Return the registered adapter for a source file path.

    Args:
        path: Source file path.

    Returns:
        Registered adapter for the file suffix, or the generic fallback.
    """
    return _ADAPTER_BY_SUFFIX.get(path.suffix.lower(), _GENERIC_ADAPTER)


__all__ = [
    "FileSemantics",
    "LanguageAdapter",
    "SemanticEdge",
    "SignatureSummary",
    "SymbolDef",
    "get_language_adapter",
]

