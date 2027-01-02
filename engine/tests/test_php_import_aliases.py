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


def _php_imports(tmp_path: Path, source: str) -> tuple[object, object, Path]:
    path = tmp_path / "Consumer.php"
    path.write_text(source, encoding="utf-8")
    direct = TreeSitterLanguageAdapter().analyze(tmp_path, path, "Consumer.php", source)
    indexed = analyze_source_file(tmp_path, path)
    assert direct.parse_error is None
    return direct, indexed, path


@pytest.mark.parametrize(
    ("mixed_case", "lowercase"),
    [
        (r"USE App\Services\Assets AS Alias;", r"use App\Services\Assets as Alias;"),
        (r"Use FUNCTION App\Services\Assets;", r"use function App\Services\Assets;"),
        (r"use CONST App\Services\Assets;", r"use const App\Services\Assets;"),
        (
            r"USE Function App\Services\Assets As Alias;",
            r"use function App\Services\Assets as Alias;",
        ),
        (r"Use Const App\Services\Assets as Alias;", r"use const App\Services\Assets as Alias;"),
    ],
)
def test_php_mixed_case_import_keywords_are_stripped(
    tmp_path: Path, mixed_case: str, lowercase: str
) -> None:
    assert is_treesitter_available()
    for declaration in (mixed_case, lowercase):
        source = f"<?php\n{declaration}\n"
        direct, indexed, path = _php_imports(tmp_path, source)

        assert direct.imports == ["App.Services.Assets"]
        assert indexed.imports == ["App.Services.Assets"]
        # The displayed source keeps its original casing and the file stays untouched.
        assert direct.signature_summary.endswith(declaration)
        assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        (r"use Functionality\Codec;", "Functionality.Codec"),
        (r"USE Functionality\Codec AS Codec;", "Functionality.Codec"),
        (r"use CONST Functionality\Codec;", "Functionality.Codec"),
        (r"Use FUNCTION Functionality\Codec;", "Functionality.Codec"),
    ],
)
def test_php_keyword_like_namespace_keeps_its_casing(
    tmp_path: Path, declaration: str, expected: str
) -> None:
    assert is_treesitter_available()
    source = f"<?php\n{declaration}\n"
    direct, indexed, path = _php_imports(tmp_path, source)

    assert direct.imports == [expected]
    assert indexed.imports == [expected]
    assert direct.signature_summary.endswith(declaration)
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declaration", "legacy_import"),
    [
        (r"use App\Services\Assets AS Alias;", "App.Services.Assets AS Alias"),
        (r"Use FUNCTION App\Services\Assets;", "Use FUNCTION App.Services.Assets"),
    ],
)
async def test_refresh_replaces_legacy_php_edge_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace, declaration: str, legacy_import: str
) -> None:
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    path = tmp_path / "Consumer.php"
    path.write_text(f"<?php\n{declaration}\n", encoding="utf-8")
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
            staticmethod(lambda *_: [legacy_import]),
        )
        assert (await refresh_pipeline(tmp_path)).overall_status == "success"
        assert imported_modules() == [f"module:{legacy_import}"]

    refreshed = await refresh_pipeline(tmp_path)
    assert refreshed.head_sha == head and refreshed.mode == "full"
    assert imported_modules() == ["module:App.Services.Assets"]
    assert (await refresh_pipeline(tmp_path)).mode == "noop"
