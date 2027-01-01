"""Entry-point guard detection in the TypeScript/JavaScript adapter."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from repobrain_engine import __version__
from repobrain_engine.hub import generation_snapshot as generation
from repobrain_engine.hub import incremental
from repobrain_engine.hub.language_adapters import get_language_adapter
from repobrain_engine.hub.language_adapters.typescript_adapter import (
    TypeScriptLanguageAdapter,
)
from repobrain_engine.hub.storage import atomic_write_text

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
        "if(require.main==module) main();\n",
        "if (require.main\t===\tmodule) main();\n",
        "if (require.main ==\tmodule) { main(); }\n",
        "if (require\t.\tmain\t==\tmodule) main();\n",
        "if (import.meta.main) main();\n",
        "// Run directly:\nif (import.meta.main) main('now'); // not on import\n",
    ],
)
def test_real_guards_mark_main_as_entry_point(guard: str) -> None:
    semantics = _analyze(MAIN + guard)

    assert semantics.entrypoints == ["main"]
    assert [(s.name, s.is_entrypoint) for s in semantics.symbols] == [("main", True)]


@pytest.mark.parametrize(
    "text",
    [
        "if (import.meta.mainly) main();\n",
        "if (require.main === moduleName) main();\n",
        "if (myrequire.main === module) main();\n",
        "if (obj.require.main === module) main();\n",
        "if (obj.require.main == module) main();\n",
        "if (obj. require.main === module) main();\n",
        "if (obj.\trequire.main === module) main();\n",
        "if (require.main == moduleName) main();\n",
    ],
)
def test_guard_prefixes_inside_longer_identifiers_are_ignored(text: str) -> None:
    semantics = _analyze(MAIN + text)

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


def test_cache_from_an_older_guard_schema_reanalyzes_unchanged_files(tmp_path, commit_workspace):
    def snapshot(head, previous=None):
        result = incremental.build_workspace_snapshot(tmp_path, head, previous=previous)
        del result["created_at"]
        return result

    atomic_write_text(tmp_path / "tool.js", MAIN + "if(require.main==module) main();\n")
    head = commit_workspace(tmp_path)
    expected = snapshot(head)
    directory = tmp_path / ".repobrain/baseline"
    generation.save_snapshot(directory, expected)
    previous = generation._load_snapshot_from_root(directory)
    adapter = get_language_adapter(Path("tool.js"))
    cache_path = directory / "semantic_cache.json"

    with patch.object(adapter, "analyze", wraps=adapter.analyze) as analyze:
        assert snapshot(head, previous) == expected
        analyze.assert_not_called()

    # A cache written before the identifier-boundary guard detector is discarded
    # even though the file bytes are unchanged.
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    cached["version"] = f"1:{__version__}:{sys.version}"
    atomic_write_text(cache_path, json.dumps(cached))
    with patch.object(adapter, "analyze", wraps=adapter.analyze) as analyze:
        assert snapshot(head, previous) == expected
        assert [call.args[2] for call in analyze.call_args_list] == ["tool.js"]
