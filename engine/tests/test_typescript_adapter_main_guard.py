"""Entry-point guard detection in the TypeScript/JavaScript adapter."""
from __future__ import annotations

from pathlib import Path

import pytest
from repobrain_engine.hub.language_adapters.typescript_adapter import (
    TypeScriptLanguageAdapter,
)

MAIN = "function main() {}\n"


def _analyze(content: str, name: str = "tool.js"):
    return TypeScriptLanguageAdapter().analyze(Path("."), Path(name), name, content)


@pytest.mark.parametrize(
    "text",
    [
        "// if (require.main === module) main();\n",
        "main; // import.meta.main\n",
        "/* if (require.main == module) main(); */\n",
        "/*\n * if (import.meta.main) main();\n */\n",
        "const usage = 'if (require.main === module) main()';\n",
        'const usage = "import.meta.main";\n',
        "const usage = `\n  if (import.meta.main) main();\n`;\n",
        "const usage = 'it\\'s import.meta.main';\n",
    ],
)
def test_guard_text_in_comments_and_strings_is_ignored(text: str) -> None:
    semantics = _analyze(MAIN + text)

    assert semantics.entrypoints == []
    assert [(s.name, s.is_entrypoint) for s in semantics.symbols if s.name == "main"] == [
        ("main", False)
    ]


@pytest.mark.parametrize(
    "guard",
    [
        "if (require.main === module) main();\n",
        "if (require.main == module) { main(); }\n",
        "if (require.main===module) main();\n",
        "if (require.main==module) main();\n",
        "if (require.main\t===\tmodule) main();\n",
        "if (import.meta.main) main();\n",
        "// Run directly:\nif (import.meta.main) main('now'); // not on import\n",
    ],
)
def test_real_guards_mark_main_as_entry_point(guard: str) -> None:
    semantics = _analyze(MAIN + guard)

    assert semantics.entrypoints == ["main"]
    assert [(s.name, s.is_entrypoint) for s in semantics.symbols if s.name == "main"] == [
        ("main", True)
    ]


@pytest.mark.parametrize(
    "non_guard",
    [
        "if (import.meta.mainly) main();\n",
        "if (require.main === moduleName) main();\n",
        "if (myrequire.main === module) main();\n",
        "if (obj.require.main === module) main();\n",
        "if (myimport.meta.main) main();\n",
    ],
)
def test_identifier_boundary_non_guards_are_ignored(non_guard: str) -> None:
    semantics = _analyze(MAIN + non_guard)

    assert semantics.entrypoints == []
    assert [(s.name, s.is_entrypoint) for s in semantics.symbols if s.name == "main"] == [
        ("main", False)
    ]


@pytest.mark.parametrize(
    "before",
    [
        "const App = () => (\n  <p>Don't panic</p>\n);\n",
        "const quotes = /'/g;\n",
        "const text = 'one \\\n two';\n",
    ],
)
def test_quotes_before_a_real_guard_do_not_hide_it(before: str) -> None:
    semantics = _analyze(before + MAIN + "if (import.meta.main) main();\n", "tool.jsx")

    assert semantics.entrypoints == ["main"]


def test_tab_separated_require_main_guard_is_recognized() -> None:
    semantics = _analyze(MAIN + "if (require.main\t===\tmodule) main();\n")

    assert semantics.entrypoints == ["main"]


def test_stale_semantic_cache_version_is_not_reused() -> None:
    import sys

    from repobrain_engine import __version__
    from repobrain_engine.hub._semantic_cache import SEMANTIC_VERSION, CachedFile, SemanticCache

    assert SEMANTIC_VERSION.startswith("2:")
    stale = SemanticCache(version=f"1:{__version__}:{sys.version}")
    stale.files["app.js"] = CachedFile(checksum="abc")
    fresh = SemanticCache()

    stale.reuse(fresh, {"app.js": "abc"})

    assert "app.js" not in fresh.files
