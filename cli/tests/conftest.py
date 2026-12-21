"""Pytest configuration for the CLI test suite.

Tests must not depend on the developer's own ~/.config/repobrain/.env
(user-level runner defaults), so every test gets an isolated home directory.
"""
import os
from pathlib import Path

import pytest


def _existing_tree_sitter_cache_dir() -> str | None:
    """Reuse an already-populated tree-sitter cache before HOME is isolated."""
    configured = os.environ.get("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", "").strip()
    if configured:
        return configured
    try:
        import tree_sitter_language_pack as ts_pack

        if ts_pack.downloaded_languages():
            return str(ts_pack.cache_dir())
    except (ImportError, OSError, AttributeError):
        return None
    return None


_HOST_TREE_SITTER_CACHE_DIR = _existing_tree_sitter_cache_dir()


@pytest.fixture(autouse=True)
def isolated_home(tmp_path_factory, tmp_path, monkeypatch):
    """Point every notion of the user's home at an empty per-test directory.

    ``Path.home()`` resolves ``HOME`` on POSIX but ``USERPROFILE`` on Windows,
    so both are set and ``Path.home`` itself is pinned: without that, the
    Windows runners would still consult the real home directory.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    ts_cache = _HOST_TREE_SITTER_CACHE_DIR or str(
        tmp_path_factory.getbasetemp() / "tree-sitter-language-pack-cache"
    )
    monkeypatch.setenv("TREE_SITTER_LANGUAGE_PACK_CACHE_DIR", ts_cache)
    try:
        import tree_sitter_language_pack as ts_pack

        if hasattr(ts_pack, "configure") and hasattr(ts_pack, "PackConfig"):
            ts_pack.configure(ts_pack.PackConfig(cache_dir=ts_cache))
    except (ImportError, OSError):
        pass
    return home
