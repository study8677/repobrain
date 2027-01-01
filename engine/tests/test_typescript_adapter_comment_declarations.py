"""Illustrative declarations inside comments and template text are not symbols."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from repobrain_engine.hub import _semantic_cache
from repobrain_engine.hub.language_adapters.typescript_adapter import (
    TypeScriptLanguageAdapter,
)
from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
from repobrain_engine.hub.storage import knowledge_root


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


@pytest.mark.asyncio
async def test_full_refresh_replaces_stale_symbols_at_same_head(tmp_path, monkeypatch, commit_workspace):
    source = tmp_path / "src" / "tool.ts"
    source.parent.mkdir()
    source.write_text(
        "/*\n"
        "function example() {}\n"
        "*/\n"
        "const usage = `\n"
        "class Illustrated {}\n"
        "`;\n"
        "export function real(a: number): number { return a; }\n",
        encoding="utf-8",
    )
    head = commit_workspace(tmp_path)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")

    def symbols():
        graph = json.loads((knowledge_root(tmp_path) / "knowledge_graph.json").read_text(encoding="utf-8"))
        return {node["label"]: node for node in graph["nodes"] if node["id"].startswith("symbol:src/tool.ts:")}

    # Build the old generation through the real scan-only refresh path.
    with monkeypatch.context() as old:
        old.setattr(_semantic_cache, "SEMANTIC_VERSION", "2:" + _semantic_cache.SEMANTIC_VERSION.partition(":")[2])
        old.setattr(TypeScriptLanguageAdapter, "_match_starts_in_code", lambda self, masked, offset: True)
        first = await refresh_pipeline(tmp_path)
        assert first.overall_status == "success" and first.head_sha == head
        assert {"example", "Illustrated", "real"} <= symbols().keys()

    rebuilt = await refresh_pipeline(tmp_path, full=True)
    assert rebuilt.overall_status == "success" and rebuilt.head_sha == head
    corrected = symbols()
    assert "example" not in corrected
    assert "Illustrated" not in corrected
    assert corrected["real"]["lineno"] == 7
    assert corrected["real"]["signature"] == "export function real(a: number): number { return a; }"
