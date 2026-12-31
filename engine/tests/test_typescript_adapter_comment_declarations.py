"""Illustrative declarations inside comments and template text are not symbols."""
from __future__ import annotations

from pathlib import Path

from repobrain_engine.hub.language_adapters.typescript_adapter import (
    TypeScriptLanguageAdapter,
)


def _symbols(content: str, name: str = "tool.ts"):
    return TypeScriptLanguageAdapter().analyze(Path("."), Path(name), name, content).symbols


def test_a_block_comment_without_leading_asterisks_contributes_no_symbols():
    content = (
        "/*\n"
        "function example() {\n"
        "  return 1;\n"
        "}\n"
        "class Illustrated {}\n"
        "*/\n"
        "export function real(): number {\n"
        "  return 2;\n"
        "}\n"
    )
    assert [symbol.name for symbol in _symbols(content)] == ["real"]


def test_a_template_literal_contributes_no_symbols():
    content = (
        "const usage = `\n"
        "function example() {\n"
        "  return 1;\n"
        "}\n"
        "`;\n"
        "export class Real {\n"
        "  value = 1;\n"
        "}\n"
    )
    assert [symbol.name for symbol in _symbols(content)] == ["Real"]


def test_genuine_declarations_keep_their_line_numbers_and_signatures():
    content = (
        "/*\n"
        "function example() {\n"
        "}\n"
        "*/\n"
        "export function real(a: number): number {\n"
        "  return a;\n"
        "}\n"
    )
    [symbol] = _symbols(content)
    assert symbol.name == "real"
    assert symbol.line == 5
    assert "function real(a: number): number" in symbol.signature
