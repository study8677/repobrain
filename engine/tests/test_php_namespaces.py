"""Check PHP namespace identities in direct and indexed analysis."""

import json
from pathlib import Path

import pytest
from repobrain_engine.hub import incremental
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
)
from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
from repobrain_engine.hub.semantic_index import analyze_source_file
from repobrain_engine.hub.storage import knowledge_root


@pytest.mark.parametrize(
    "declaration",
    [
        "namespace App\\Services;",
        "NAMESPACE App\\Services;",
        "NameSpace\nApp\\Services;",
        "namespace /* services */ App\\Services;",
    ],
)
def test_php_namespace_identity_ignores_keyword_case_and_line_breaks(
    tmp_path: Path, declaration: str
) -> None:
    path = tmp_path / "Assets.php"
    path.write_text(f"<?php\n{declaration}\n\nclass Assets {{}}\n", encoding="utf-8")

    semantics = analyze_source_file(tmp_path, path)

    assert semantics.parse_error is None
    assert semantics.package_name == "App\\Services"
    assert semantics.package_identity == "App.Services"
    assert "App.Services.Assets" in semantics.provided_modules


@pytest.mark.parametrize("source", ["class Assets {}", "namespace {\nclass Assets {}\n}"])
def test_php_without_a_named_namespace_keeps_the_path_identity(tmp_path: Path, source: str) -> None:
    path = tmp_path / "Assets.php"
    path.write_text(f"<?php\n{source}\n", encoding="utf-8")

    semantics = analyze_source_file(tmp_path, path)

    assert semantics.package_name is None
    assert semantics.package_identity == "Assets"


@pytest.mark.asyncio
async def test_old_generation_restores_php_namespace_edge_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    services = tmp_path / "services"
    services.mkdir()
    (services / "Assets.php").write_text(
        "<?php\nNAMESPACE App\\Services;\n\nclass Assets {}\n", encoding="utf-8"
    )
    (tmp_path / "Consumer.php").write_text(
        "<?php\nuse App\\Services\\Assets;\n", encoding="utf-8"
    )
    head = commit_workspace(tmp_path)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")

    def graph() -> str:
        path = knowledge_root(tmp_path) / "knowledge_graph.json"
        return json.dumps(json.loads(path.read_text(encoding="utf-8")), sort_keys=True)

    with monkeypatch.context() as old:
        old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v6")
        old.setattr(
            TreeSitterLanguageAdapter, "_extract_package_name", staticmethod(lambda *_: None)
        )
        await refresh_pipeline(tmp_path)
        stale = graph()

    rebuilt = await refresh_pipeline(tmp_path)
    assert (rebuilt.overall_status, rebuilt.mode, rebuilt.head_sha) == ("success", "full", head)
    assert graph() != stale
    assert (await refresh_pipeline(tmp_path)).mode == "noop"
