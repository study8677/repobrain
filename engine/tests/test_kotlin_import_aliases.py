"""Check Kotlin import aliases in direct, indexed, and refresh analysis."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from repobrain_engine.hub.knowledge_graph import build_knowledge_graph
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
)
from repobrain_engine.hub.scanner import full_scan
from repobrain_engine.hub.semantic_index import analyze_source_file


@pytest.mark.parametrize(
    ("ts_lang", "statement", "expected"),
    [
        ("kotlin", "import com.demo.Util as Helper", ["com.demo.Util"]),
        ("kotlin", "import com.demo.Util\tas\tHelper", ["com.demo.Util"]),
        ("kotlin", "import com.demo.Util \tas Helper", ["com.demo.Util"]),
        ("kotlin", "import com.demo.Util\t as\t Helper", ["com.demo.Util"]),
        ("kotlin", "import com.demo.Util  as  Helper", ["com.demo.Util"]),
        ("kotlin", "import\tcom.demo.Util\tas\tHelper", ["com.demo.Util"]),
        ("kotlin", "import com.demo.Util\nas\nHelper", ["com.demo.Util"]),
        ("kotlin", "import com.demo.Util\n    as Helper", ["com.demo.Util"]),
        ("kotlin", "import com.demo.Util", ["com.demo.Util"]),
        ("kotlin", "import com.demo.*", ["com.demo.*"]),
        ("kotlin", "import com.demo.asTools", ["com.demo.asTools"]),
        ("kotlin", "import com.demo.AsHelper", ["com.demo.AsHelper"]),
        ("kotlin", "import com.Demo.Util\tas\tHelper", ["com.Demo.Util"]),
        ("kotlin", "import com.demo.Util AS Helper", ["com.demo.Util AS Helper"]),
        ("kotlin", "import com.demo.Util as `Helper`", ["com.demo.Util"]),
        ("java", "import java.util.List;", ["java.util.List"]),
        ("java", "import static java.lang.Math.PI;", ["java.lang.Math.PI"]),
        ("java", "import com.demo.Util\tas\tHelper;", ["com.demo.Util\tas\tHelper"]),
    ],
)
def test_kotlin_import_aliases_normalize_whitespace_preserving_java(
    ts_lang: str, statement: str, expected: list[str]
) -> None:
    raw = statement.encode("utf-8")
    node = SimpleNamespace(start_byte=0, end_byte=len(raw))
    assert TreeSitterLanguageAdapter._extract_imports(ts_lang, node, raw) == expected


def test_kotlin_tab_import_aliases_source_and_index_regression(tmp_path: Path) -> None:
    src = (
        "package com.demo\n"
        "import com.demo.Util\tas\tHelper\n"
        "import com.demo.Helper as H\n"
        "import com.demo.Util \tas Mixed\n"
        "import com.demo.Other\t as\t O\n"
        "import\tcom.demo.TabLead\tas\tTL\n"
        "import com.demo.Wrap\nas\nW\n"
        "import com.demo.asTools\n"
        "import com.demo.AsHelper\n"
        "import com.Demo.CasePkg\n"
        "import com.demo.*\n"
    )
    path = tmp_path / "src" / "Imports.kt"
    path.parent.mkdir(parents=True)
    path.write_text(src, encoding="utf-8")

    direct = TreeSitterLanguageAdapter().analyze(tmp_path, path, "src/Imports.kt", src)
    sem = analyze_source_file(tmp_path, path)
    expected = [
        "com.demo.Util",
        "com.demo.Helper",
        "com.demo.Other",
        "com.demo.TabLead",
        "com.demo.Wrap",
        "com.demo.asTools",
        "com.demo.AsHelper",
        "com.Demo.CasePkg",
        "com.demo.*",
    ]
    assert direct.parse_error is None
    assert sem.language == "Kotlin"
    assert direct.imports == expected
    assert sem.imports == expected
    assert path.read_text(encoding="utf-8") == src
    assert "import com.demo.Util\tas\tHelper" in direct.signature_summary

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    import_targets = {e["to"] for e in graph["edges"] if e["type"] == "imports"}
    assert import_targets == {f"module:{item}" for item in expected}
    assert all("\tas\t" not in t and " as " not in t for t in import_targets)


@pytest.mark.asyncio
async def test_refresh_replaces_legacy_kotlin_tab_import_edge_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    """First refresh rebuilds a v9 index with a tabbed Kotlin alias; next is a no-op."""
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_lifecycle import generation_config, load_baseline
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    path = tmp_path / "Main.kt"
    path.write_text(
        "package com.demo\nimport com.demo.Util\tas\tHelper\n", encoding="utf-8"
    )
    head = commit_workspace(tmp_path)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    reset_settings()

    def imported_modules() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "imports"]

    try:
        with monkeypatch.context() as old:
            old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v9")
            old.setattr(
                TreeSitterLanguageAdapter,
                "_extract_imports",
                staticmethod(lambda *_: ["com.demo.Util\tas\tHelper"]),
            )
            assert (await refresh_pipeline(tmp_path)).overall_status == "success"
            assert imported_modules() == ["module:com.demo.Util\tas\tHelper"]
            old_pointer, old_snapshot = load_baseline(
                tmp_path, generation_config(grouping_version="functional-groups-v9")
            )
            assert old_pointer is not None and old_snapshot is not None
            assert old_snapshot["grouping_version"] == "functional-groups-v9"

        refreshed = await refresh_pipeline(tmp_path)
        assert refreshed.head_sha == head and refreshed.mode == "full"
        upgraded_pointer, upgraded_snapshot = load_baseline(
            tmp_path, generation_config(grouping_version="functional-groups-v10")
        )
        assert upgraded_pointer is not None and upgraded_pointer != old_pointer
        assert upgraded_snapshot is not None
        assert upgraded_snapshot["grouping_version"] == "functional-groups-v10"
        assert imported_modules() == ["module:com.demo.Util"]
        assert (await refresh_pipeline(tmp_path)).mode == "noop"
    finally:
        reset_settings()
