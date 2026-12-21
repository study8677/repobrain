"""Pytest configuration helpers.

This conftest ensures the engine root is on `sys.path` so tests can import
the `repobrain_engine` package regardless of how pytest is invoked.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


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

    Settings now read the optional user defaults file
    (~/.config/repobrain/.env); tests must not inherit the developer's.
    ``Path.home()`` resolves ``HOME`` on POSIX but ``USERPROFILE`` on Windows,
    so both are set and ``Path.home`` itself is pinned.

    ``tree_sitter_language_pack`` resolves its parser cache from the
    platform's user directories (``$HOME``/``$XDG_CACHE_HOME`` on Unix,
    ``%LOCALAPPDATA%`` on Windows). Redirecting the home can leave that
    discovery with no directory to use, and on the Windows CI runners it
    reported none, failing every test that downloads a non-Python parser
    (rust, java, kotlin, ...). Reuse an already-populated host cache when
    present so offline/local runs do not fail trying to re-download parsers,
    and otherwise point the pack at pytest's per-run temporary root.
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


@pytest.fixture
def commit_workspace():
    """Return a helper that initializes and commits a clean fixture repo."""

    def _commit(path: Path) -> str:
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
        subprocess.run(["git", "add", "-f", "."], cwd=path, check=True)
        subprocess.run(["git", "commit", "-qm", "fixture baseline"], cwd=path, check=True)
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()

    return _commit
