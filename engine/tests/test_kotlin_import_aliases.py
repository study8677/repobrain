"""Check Kotlin import aliases in direct and indexed analysis."""

import json
from pathlib import Path

import pytest
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
    is_treesitter_available,
)
from repobrain_engine.hub.semantic_index import analyze_source_file


@pytest.mark.parametrize(
    ("filename", "declaration", "expected"),
    [
        ("Consumer.kt", "import com.demo.Util as Helper", "com.demo.Util"),
        ("Consumer.kt", "import com.demo.Util\tas\tHelper", "com.demo.Util"),
        ("Consumer.kt", "import com.demo.Util", "com.demo.Util"),
        ("Consumer.kt", "import com.demo.asTools", "com.demo.asTools"),
        ("Consumer.java", "import com.demo.Util;", "com.demo.Util"),
    ],
)
def test_imports_ignore_kotlin_alias_syntax(
    tmp_path: Path, filename: str, declaration: str, expected: str
) -> None:
    assert is_treesitter_available()
    source = f"{declaration}\n"
    path = tmp_path / filename
    path.write_text(source, encoding="utf-8")

    direct = TreeSitterLanguageAdapter().analyze(tmp_path, path, filename, source)
    indexed = analyze_source_file(tmp_path, path)

    assert direct.parse_error is None
    assert direct.imports == [expected]
    assert indexed.imports == [expected]
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
async def test_refresh_replaces_legacy_kotlin_edge_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    path = tmp_path / "Consumer.kt"
    path.write_text("import com.demo.Util\tas\tHelper\n", encoding="utf-8")
    head = commit_workspace(tmp_path)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")

    def imported_modules() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "imports"]

    with monkeypatch.context() as old:
        old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v7")
        old.setattr(
            TreeSitterLanguageAdapter, "_extract_imports",
            staticmethod(lambda *_: ["com.demo.Util\tas\tHelper"]),
        )
        assert (await refresh_pipeline(tmp_path)).overall_status == "success"
        assert imported_modules() == ["module:com.demo.Util\tas\tHelper"]

    refreshed = await refresh_pipeline(tmp_path)
    assert refreshed.head_sha == head and refreshed.mode == "full"
    assert imported_modules() == ["module:com.demo.Util"]
    assert (await refresh_pipeline(tmp_path)).mode == "noop"
