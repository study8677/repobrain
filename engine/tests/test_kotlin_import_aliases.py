"""Check Kotlin import identities in source and persisted indexes."""

import json
from pathlib import Path

import pytest
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
)
from repobrain_engine.hub.semantic_index import analyze_source_file


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        ("import com.demo.Util as Helper", "com.demo.Util"),
        ("import com.demo.Util\tas\tHelper", "com.demo.Util"),
        ("import com.demo.Util", "com.demo.Util"),
        ("import com.demo.asTools", "com.demo.asTools"),
        ("import com.demo.`Used as Alias`\tas Helper", "com.demo.`Used as Alias`"),
        ("import com.demo.*", "com.demo.*"),
    ],
)
def test_kotlin_import_identity(
    tmp_path: Path, declaration: str, expected: str
) -> None:
    source = declaration + "\n"
    path = tmp_path / "Consumer.kt"
    path.write_text(source, encoding="utf-8")

    direct = TreeSitterLanguageAdapter().analyze(tmp_path, path, path.name, source)
    indexed = analyze_source_file(tmp_path, path)

    assert direct.parse_error is None
    assert direct.imports == indexed.imports == [expected]
    assert direct.signature_summary.endswith(declaration)
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.asyncio
async def test_refresh_replaces_stale_kotlin_alias_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    legacy = "com.demo.Util\tas\tHelper"
    (tmp_path / "Consumer.kt").write_text(f"import {legacy}\n", encoding="utf-8")
    head = commit_workspace(tmp_path)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")

    def imported_modules() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "imports"]

    with monkeypatch.context() as old:
        old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v7")
        old.setattr(
            TreeSitterLanguageAdapter,
            "_extract_imports",
            staticmethod(lambda *_: [legacy]),
        )
        assert (await refresh_pipeline(tmp_path)).overall_status == "success"
        assert imported_modules() == [f"module:{legacy}"]

    refreshed = await refresh_pipeline(tmp_path)
    assert refreshed.head_sha == head and refreshed.mode == "full"
    assert imported_modules() == ["module:com.demo.Util"]
    assert (await refresh_pipeline(tmp_path)).mode == "noop"
