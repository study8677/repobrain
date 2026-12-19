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
    (rust, java, kotlin, ...). Give the pack an explicit cache directory
    instead — the override it honours on every platform. The directory is
    shared across the run so the parser bundles download once, and stays
    inside pytest's per-run temporary root, so the developer's real cache is
    never touched.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv(
        "TREE_SITTER_LANGUAGE_PACK_CACHE_DIR",
        str(tmp_path_factory.getbasetemp() / "tree-sitter-language-pack-cache"),
    )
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
