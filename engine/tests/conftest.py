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
def isolated_home(tmp_path, monkeypatch):
    """Point every notion of the user's home at an empty per-test directory.

    Settings now read the optional user defaults file
    (~/.config/repobrain/.env); tests must not inherit the developer's.
    ``Path.home()`` resolves ``HOME`` on POSIX but ``USERPROFILE`` on
    Windows, so both are set and ``Path.home`` itself is pinned.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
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
