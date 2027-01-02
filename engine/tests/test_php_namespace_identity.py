"""Check PHP namespace identities across keyword casing and line breaks."""
import json
from pathlib import Path

import pytest
from repobrain_engine.hub.knowledge_graph import build_knowledge_graph
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
    is_treesitter_available,
)
from repobrain_engine.hub.scanner import full_scan
from repobrain_engine.hub.semantic_index import analyze_source_file


@pytest.mark.parametrize(
    "declaration",
    [
        "namespace App\\Services;",
        "NAMESPACE App\\Services;",
        "NameSpace App\\Services;",
        "NameSpace\nApp\\Services;",
        "namespace\n\tApp\\Services;",
    ],
)
def test_php_namespace_identity_ignores_keyword_casing_and_line_breaks(
    tmp_path: Path, declaration: str
) -> None:
    assert is_treesitter_available()
    source = f"<?php\n{declaration}\n\nclass Assets {{\n    public function path(): string {{ return ''; }}\n}}\n"
    path = tmp_path / "Services" / "Assets.php"
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")

    sem = analyze_source_file(tmp_path, path)
    assert sem.parse_error is None
    assert sem.package_name == "App\\Services"
    assert sem.package_identity == "App.Services"
    assert sem.provided_modules == [
        "Services.Assets",
        "Services/Assets",
        "Assets.php",
        "App.Services",
        "App.Services.Assets",
    ]
    symbol = next(s for s in sem.symbols if s.name == "Assets")
    assert symbol.kind == "class"
    assert symbol.qualified_name == "Assets"

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    edges = {(edge["type"], edge["to"]) for edge in graph["edges"]}
    assert ("declares_package", "module:App.Services") in edges
    assert ("defines", "symbol:Services/Assets.php:Assets") in edges


def test_php_mixed_case_namespace_keeps_declared_casing(tmp_path: Path) -> None:
    source = "<?php\nNameSpace App\\ServiceProviders;\n\nclass URLFactory {}\n"
    path = tmp_path / "URLFactory.php"
    path.write_text(source, encoding="utf-8")

    sem = analyze_source_file(tmp_path, path)
    assert sem.package_identity == "App.ServiceProviders"
    assert "App.ServiceProviders.URLFactory" in sem.provided_modules


def test_php_file_without_namespace_keeps_path_fallback(tmp_path: Path) -> None:
    source = "<?php\nclass LegacyThing {}\n"
    path = tmp_path / "legacy" / "LegacyThing.php"
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")

    sem = analyze_source_file(tmp_path, path)
    assert sem.package_name is None
    assert sem.package_identity == "legacy.LegacyThing"


@pytest.mark.asyncio
async def test_refresh_reindexes_legacy_php_namespace_identity_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    """An index built before the fix must be rebuilt, and the next refresh do nothing."""
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    path = tmp_path / "Src" / "Assets.php"
    path.parent.mkdir(parents=True)
    path.write_text(
        "<?php\nNameSpace\nApp\\Services;\n\nclass Assets {}\n", encoding="utf-8"
    )
    head = commit_workspace(tmp_path)

    def declared_packages() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "declares_package"]

    try:
        with monkeypatch.context() as old:
            old.setenv("RB_REFRESH_SCAN_ONLY", "1")
            reset_settings()
            old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v9")
            old.setattr(
                TreeSitterLanguageAdapter,
                "_extract_package_name",
                staticmethod(lambda *_, **__: None),
            )
            assert (await refresh_pipeline(tmp_path)).overall_status == "success"
            assert declared_packages() == ["module:Src.Assets"]

        with monkeypatch.context() as cur:
            cur.setenv("RB_REFRESH_SCAN_ONLY", "1")
            reset_settings()
            refreshed = await refresh_pipeline(tmp_path)
            assert refreshed.head_sha == head and refreshed.mode == "full"
            assert declared_packages() == ["module:App.Services"]
            assert (await refresh_pipeline(tmp_path)).mode == "noop"
    finally:
        reset_settings()
