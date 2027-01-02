"""Check PHP import aliases in direct and indexed analysis."""

import json
from pathlib import Path

import pytest
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
    is_treesitter_available,
)
from repobrain_engine.hub.semantic_index import analyze_source_file


@pytest.mark.parametrize(
    "declaration",
    [
        r"use App\Services\Assets;",
        r"use App\Services\Assets as Alias;",
        "use App\\Services\\Assets\tas\tAlias;",
        "use App\\Services\\Assets  AS   Alias;",
        "use App\\Services\\Assets\n    aS Alias;",
    ],
)
@pytest.mark.parametrize("kind", ["", "function ", "const "])
def test_php_single_imports_ignore_alias_syntax(
    tmp_path: Path, declaration: str, kind: str
) -> None:
    assert is_treesitter_available()
    declaration = declaration.replace("use ", f"use {kind}", 1)
    source = f"<?php\n{declaration}\n"
    path = tmp_path / "Consumer.php"
    path.write_text(source, encoding="utf-8")

    direct = TreeSitterLanguageAdapter().analyze(tmp_path, path, "Consumer.php", source)
    indexed = analyze_source_file(tmp_path, path)

    assert direct.parse_error is None
    assert direct.imports == ["App.Services.Assets"]
    assert indexed.imports == ["App.Services.Assets"]
    assert path.read_text(encoding="utf-8") == source
    assert direct.signature_summary.endswith(source.strip().split("\n", 1)[1])


@pytest.mark.asyncio
async def test_refresh_replaces_legacy_php_edge_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    path = tmp_path / "Consumer.php"
    path.write_text("<?php\nuse App\\Services\\Assets AS Alias;\n", encoding="utf-8")
    head = commit_workspace(tmp_path)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")

    def imported_modules() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "imports"]

    with monkeypatch.context() as old:
        old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v5")
        old.setattr(
            TreeSitterLanguageAdapter, "_extract_imports",
            staticmethod(lambda *_: ["App.Services.Assets AS Alias"]),
        )
        assert (await refresh_pipeline(tmp_path)).overall_status == "success"
        assert imported_modules() == ["module:App.Services.Assets AS Alias"]

    refreshed = await refresh_pipeline(tmp_path)
    assert refreshed.head_sha == head and refreshed.mode == "full"
    assert imported_modules() == ["module:App.Services.Assets"]
    assert (await refresh_pipeline(tmp_path)).mode == "noop"
