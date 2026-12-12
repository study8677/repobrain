"""Pytest configuration for the CLI test suite.

Tests must not depend on the developer's own ~/.config/repobrain/.env
(user-level runner defaults), so every test gets an isolated home directory.
"""
import pytest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Point HOME at an empty per-test directory."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home
