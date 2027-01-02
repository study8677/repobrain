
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
