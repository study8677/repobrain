"""Pytest configuration for the CLI test suite.

Tests must not depend on the developer's own ~/.config/repobrain/.env
(user-level runner defaults), so every test gets an isolated home directory.
"""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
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
    return home
