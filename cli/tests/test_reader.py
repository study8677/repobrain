"""Tests for rb_cli.reader module."""
from pathlib import Path

import pytest
from rb_cli.reader import read_repobrain_context


def test_read_repobrain_context_empty(tmp_path: Path) -> None:
    """Returns empty dict when .repobrain/ does not exist."""
    assert read_repobrain_context(tmp_path) == {}


def test_read_repobrain_context_reads_md(tmp_path: Path) -> None:
    """Reads .md files from .repobrain/ directory."""
    rb_dir = tmp_path / ".repobrain"
    rb_dir.mkdir()
    (rb_dir / "rules.md").write_text("# Rules\nBe nice.", encoding="utf-8")
    (rb_dir / "conventions.md").write_text("# Conventions", encoding="utf-8")
    (rb_dir / "not-md.txt").write_text("ignored", encoding="utf-8")

    result = read_repobrain_context(tmp_path)
    assert "rules.md" in result
    assert "conventions.md" in result
    assert "not-md.txt" not in result
    assert "Be nice." in result["rules.md"]


def test_read_repobrain_context_skips_invalid_utf8(tmp_path: Path) -> None:
    """Skips undecodable Markdown files before and after valid files."""
    rb_dir = tmp_path / ".repobrain"
    rb_dir.mkdir()
    (rb_dir / "a_invalid.md").write_bytes(b"\xff\xfeinvalid")
    (rb_dir / "m_valid.md").write_text("# Valid\nOK", encoding="utf-8")
    (rb_dir / "z_invalid.md").write_bytes(b"bad \x80 byte")

    with pytest.warns(UserWarning, match="UnicodeDecodeError") as notices:
        result = read_repobrain_context(tmp_path)
    assert len(notices) == 2
    assert result == {"m_valid.md": "# Valid\nOK"}
