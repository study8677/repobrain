"""Tests for tree-sitter multi-language semantic adapter."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from repobrain_engine.hub.knowledge_graph import build_knowledge_graph
from repobrain_engine.hub.language_adapters import get_language_adapter
from repobrain_engine.hub.language_adapters.treesitter_adapter import (
    TreeSitterLanguageAdapter,
)
from repobrain_engine.hub.scanner import full_scan
from repobrain_engine.hub.semantic_index import analyze_source_file


def test_rust_adapter_extracts_symbols_imports_entrypoints_and_graph_edges(tmp_path: Path) -> None:
    (tmp_path / "src" / "flags").mkdir(parents=True)
    hiargs = tmp_path / "src" / "flags" / "hiargs.rs"
    hiargs.write_text(
        "pub struct HiArgs {\n    pub threads: usize,\n}\n\n"
        "impl HiArgs {\n    pub fn from_low_args() -> Self { Self { threads: 1 } }\n}\n",
        encoding="utf-8",
    )
    main_rs = tmp_path / "src" / "main.rs"
    main_rs.write_text(
        "mod flags;\n"
        "use crate::flags::hiargs::HiArgs;\n\n"
        "pub trait Matcher { fn is_match(&self) -> bool; }\n\n"
        "fn main() { let _ = HiArgs::from_low_args(); }\n",
        encoding="utf-8",
    )

    assert isinstance(get_language_adapter(main_rs), TreeSitterLanguageAdapter)
    sem = analyze_source_file(tmp_path, main_rs)
    assert sem.adapter_name == "tree-sitter"
    assert sem.language == "Rust"
    assert "main" in sem.entrypoints
    sym_kinds = {s.name: s.kind for s in sem.symbols}
    assert sym_kinds["Matcher"] == "interface"
    assert sym_kinds["main"] == "function"
    assert any("flags::hiargs" in imp for imp in sem.imports)

    hi_sem = analyze_source_file(tmp_path, hiargs)
    hi_syms = {s.name: (s.kind, s.receiver) for s in hi_sem.symbols}
    assert hi_syms["HiArgs"] == ("struct", None)
    assert hi_syms["from_low_args"] == ("method", "HiArgs")

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    assert graph["summary"]["generic_fallback_file_count"] == 0
    assert any(e["type"] == "defines" and "Matcher" in e["to"] for e in graph["edges"])


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (
            "use crate::flags::{hiargs::{HiArgs, LowArgs}, defs::Flag};",
            [
                "crate::flags",
                "crate::flags::hiargs",
                "crate::flags::hiargs::HiArgs",
                "crate::flags::hiargs::LowArgs",
                "crate::flags::defs::Flag",
            ],
        ),
        (
            "use crate::flags::{hiargs::{HiArgs as Args, LowArgs}, defs::Flag};",
            [
                "crate::flags",
                "crate::flags::hiargs",
                "crate::flags::hiargs::HiArgs",
                "crate::flags::hiargs::LowArgs",
                "crate::flags::defs::Flag",
            ],
        ),
        (
            "use {crate::flags::hiargs::HiArgs, crate::config::Settings};",
            [
                "crate::flags::hiargs::HiArgs",
                "crate::config::Settings",
            ],
        ),
        (
            "use crate::flags::{self, hiargs::{self, HiArgs}};",
            [
                "crate::flags",
                "crate::flags::hiargs",
                "crate::flags::hiargs::HiArgs",
            ],
        ),
        (
            "use crate::flags::{hiargs::{HiArgs/* alias */as Args, /* // keeps neighbor */ LowArgs}, defs::Flag};",
            [
                "crate::flags",
                "crate::flags::hiargs",
                "crate::flags::hiargs::HiArgs",
                "crate::flags::hiargs::LowArgs",
                "crate::flags::defs::Flag",
            ],
        ),
        (
            (
                "use crate::flags::{\n"
                "    // /* line comment mentioning block opener\n"
                "    hiargs::HiArgs,\n"
                "    /* // block comment mentioning line comment */\n"
                "    defs::Flag,\n"
                "};"
            ),
            [
                "crate::flags",
                "crate::flags::hiargs::HiArgs",
                "crate::flags::defs::Flag",
            ],
        ),
    ],
)
def test_rust_extract_imports_expands_nested_and_root_use_trees(
    statement: str, expected: list[str]
) -> None:
    raw = statement.encode("utf-8")
    node = SimpleNamespace(start_byte=0, end_byte=len(raw))
    assert TreeSitterLanguageAdapter._extract_imports("rust", node, raw) == expected


def test_rust_nested_use_trees_link_dependency_graph_edges(tmp_path: Path) -> None:
    from repobrain_engine.hub.module_grouping import (
        build_file_dependency_graph,
        load_module_files,
    )

    (tmp_path / "src" / "flags").mkdir(parents=True)
    (tmp_path / "src" / "flags" / "hiargs.rs").write_text(
        "pub struct HiArgs;\npub struct LowArgs;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "flags" / "defs.rs").write_text(
        "pub struct Flag;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "main.rs").write_text(
        "use crate::flags::{hiargs::{HiArgs as Args, LowArgs}, defs::Flag};\n"
        "fn main() {}\n",
        encoding="utf-8",
    )

    files = load_module_files(tmp_path / "src", tmp_path)
    dep_graph = build_file_dependency_graph(files, tmp_path)
    assert dep_graph["src/main.rs"] == {
        "src/flags/hiargs.rs",
        "src/flags/defs.rs",
    }

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    assert any(
        e["type"] == "imports" and e["to"] == "module:crate::flags::hiargs::HiArgs"
        for e in graph["edges"]
    )
    assert any(
        e["type"] == "imports" and e["to"] == "module:crate::flags::defs::Flag"
        for e in graph["edges"]
    )


def test_java_cpp_csharp_ruby_kotlin_extract_symbols_and_imports(tmp_path: Path) -> None:
    samples = {
        "src/App.java": (
            ("package com.acme.app;\n"
            "import com.acme.core.Service;\n"
            "public class App {\n"
            "    public static void main(String[] args) {}\n"
            "}\n"),
            "Java",
            {"App", "main"},
            "com.acme.core.Service",
            True,
        ),
        "src/engine.cpp": (
            ('#include "engine.h"\n'
            "namespace core {\n"
            "class Runner { public: void start() {} };\n"
            "}\n"
            "int main() { return 0; }\n"),
            "C++",
            {"Runner", "start", "main"},
            "engine.h",
            True,
        ),
        "src/UserService.cs": (
            ("using System;\n"
            "namespace Demo {\n"
            "    public interface IRepo {}\n"
            "    public class UserService { public void Run() {} }\n"
            "}\n"),
            "C#",
            {"IRepo", "UserService", "Run"},
            "System",
            False,
        ),
        "lib/worker.rb": (
            ('require_relative "helper"\n'
            "module App\n"
            "  class Worker\n"
            "    def perform; end\n"
            "  end\n"
            "end\n"),
            "Ruby",
            {"App", "Worker", "perform"},
            "helper",
            False,
        ),
        "src/Main.kt": (
            ("package com.demo\n"
            "import com.demo.Util\n"
            "class Engine { fun run() {} }\n"
            "fun main() {}\n"),
            "Kotlin",
            {"Engine", "run", "main"},
            "com.demo.Util",
            True,
        ),
    }

    for rel, (code, expected_lang, expected_syms, expected_imp, has_main) in samples.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code, encoding="utf-8")
        sem = analyze_source_file(tmp_path, path)
        assert sem.adapter_name == "tree-sitter", rel
        assert sem.language == expected_lang, rel
        names = {s.name for s in sem.symbols}
        assert expected_syms <= names, (rel, names)
        assert any(expected_imp in imp for imp in sem.imports), (rel, sem.imports)
        if has_main:
            assert "main" in sem.entrypoints, rel
        assert sem.parse_error is None, rel


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("import Foundation", ["Foundation"]),
        ("import struct Foundation.URL", ["Foundation.URL"]),
        ("import class Foo.Bar", ["Foo.Bar"]),
        ("import enum Foo.Kind", ["Foo.Kind"]),
        ("import protocol Foo.Proto", ["Foo.Proto"]),
        ("import func Foo.helper", ["Foo.helper"]),
        ("import typealias Foo.Alias", ["Foo.Alias"]),
        ("import funcTools", ["funcTools"]),
        ("import structKit", ["structKit"]),
        ("import classRegistry", ["classRegistry"]),
        ("import enumKit", ["enumKit"]),
        ("import protocolBuffers", ["protocolBuffers"]),
        ("import typealiasKit", ["typealiasKit"]),
    ],
)
def test_swift_import_extraction_requires_whitespace_after_kind(statement, expected):
    raw = statement.encode("utf-8")
    node = SimpleNamespace(start_byte=0, end_byte=len(raw))
    assert TreeSitterLanguageAdapter._extract_imports("swift", node, raw) == expected


@pytest.mark.parametrize(
    ("rel_path", "expected"),
    [
        ("src/UserTest.java", True),
        ("src/UserTests.java", True),
        ("src/OrderTest.cs", True),
        ("src/OrderTests.cs", True),
        ("src/ParserTests.swift", True),
        ("src/MainTest.kt", True),
        ("src/UserService.java", False),
        ("src/protests.swift", False),
        ("src/latest.java", False),
    ],
)
def test_is_test_file_recognizes_plural_tests_suffixes(tmp_path, rel_path, expected):
    result = analyze_source_file(tmp_path, tmp_path / rel_path, rel_path=rel_path, content="")
    assert result.is_test_file is expected


def test_php_namespace_matches_use_imports_in_dependency_graph(tmp_path: Path) -> None:
    from repobrain_engine.hub.module_grouping import (
        build_file_dependency_graph,
        load_module_files,
    )

    (tmp_path / "src" / "Services").mkdir(parents=True)
    (tmp_path / "src" / "Controllers").mkdir(parents=True)
    service = tmp_path / "src" / "Services" / "OrderService.php"
    helper = tmp_path / "src" / "Services" / "PriceHelper.php"
    controller = tmp_path / "src" / "Controllers" / "OrderController.php"

    service.write_text(
        "<?php\nnamespace App\\Services;\n\nclass OrderService {\n    public function create(): void {}\n}\n",
        encoding="utf-8",
    )
    helper.write_text(
        "<?php\nnamespace App\\Services;\n\nclass PriceHelper {\n    public function total(): int { return 0; }\n}\n",
        encoding="utf-8",
    )
    controller.write_text(
        "<?php\nnamespace App\\Controllers;\n\n"
        "use App\\Services\\OrderService;\n"
        "use \\App\\Services\\PriceHelper as Helper;\n\n"
        "class OrderController {\n    public function store(): void {}\n}\n",
        encoding="utf-8",
    )

    sem_service = analyze_source_file(tmp_path, service)
    sem_controller = analyze_source_file(tmp_path, controller)

    assert sem_service.package_identity == "App.Services"
    assert "App.Services" in sem_service.provided_modules
    assert "App.Services.OrderService" in sem_service.provided_modules
    assert sem_controller.imports == [
        "App.Services.OrderService",
        "App.Services.PriceHelper",
    ]

    files = load_module_files(tmp_path / "src", tmp_path)
    dep_graph = build_file_dependency_graph(files, tmp_path)
    assert dep_graph["src/Controllers/OrderController.php"] == {
        "src/Services/OrderService.php",
        "src/Services/PriceHelper.php",
    }

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    assert any(
        e["type"] == "declares_package" and e["to"] == "module:App.Services"
        for e in graph["edges"]
    )
    assert any(
        e["type"] == "imports" and e["to"] == "module:App.Services.OrderService"
        for e in graph["edges"]
    )


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("using MyLib.Tools;", ["MyLib.Tools"]),
        ("global using MyLib.Tools;", ["MyLib.Tools"]),
        ("global using static MyLib.Tools;", ["MyLib.Tools"]),
        ("global using Alias = MyLib.Tools;", ["MyLib.Tools"]),
        ("using Alias = MyLib.Tools;", ["MyLib.Tools"]),
        ("using Globalization.Tools;", ["Globalization.Tools"]),
        ("global\tusing MyLib.Tools;", ["MyLib.Tools"]),
    ],
)
def test_csharp_import_extraction_normalizes_global_using(statement, expected):
    raw = statement.encode("utf-8")
    node = SimpleNamespace(start_byte=0, end_byte=len(raw))
    assert TreeSitterLanguageAdapter._extract_imports("csharp", node, raw) == expected


def test_csharp_global_using_source_and_index_regression(tmp_path: Path) -> None:
    src = (
        "global using MyLib.Tools;\n"
        "global using static MyLib.Helpers;\n"
        "global using Alias = MyLib.Models;\n"
        "using Globalization.Tools;\n"
        "namespace Demo {\n"
        "    public class App {}\n"
        "}\n"
    )
    path = tmp_path / "src" / "GlobalUsings.cs"
    path.parent.mkdir(parents=True)
    path.write_text(src, encoding="utf-8")

    sem = analyze_source_file(tmp_path, path)
    assert sem.language == "C#"
    assert sem.imports == [
        "MyLib.Tools",
        "MyLib.Helpers",
        "MyLib.Models",
        "Globalization.Tools",
    ]
    assert path.read_text(encoding="utf-8") == src

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    import_targets = {e["to"] for e in graph["edges"] if e["type"] == "imports"}
    assert "module:MyLib.Tools" in import_targets
    assert "module:MyLib.Helpers" in import_targets
    assert "module:MyLib.Models" in import_targets
    assert "module:Globalization.Tools" in import_targets
    assert all("global " not in target.lower() for target in import_targets)


@pytest.mark.asyncio
async def test_refresh_replaces_legacy_csharp_global_using_edge_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    """The first refresh must rebuild an index from before the fix, and the next one do nothing."""
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    path = tmp_path / "GlobalUsings.cs"
    path.write_text(
        "global using MyLib.Tools;\nnamespace Demo {\n    public class App {}\n}\n",
        encoding="utf-8",
    )
    head = commit_workspace(tmp_path)

    def imported_modules() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "imports"]

    try:
        with monkeypatch.context() as old:
            old.setenv("RB_REFRESH_SCAN_ONLY", "1")
            reset_settings()
            old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v7")
            old.setattr(
                TreeSitterLanguageAdapter,
                "_extract_imports",
                staticmethod(lambda *_: ["global using MyLib.Tools"]),
            )
            assert (await refresh_pipeline(tmp_path)).overall_status == "success"
            assert imported_modules() == ["module:global using MyLib.Tools"]

        with monkeypatch.context() as cur:
            cur.setenv("RB_REFRESH_SCAN_ONLY", "1")
            reset_settings()
            refreshed = await refresh_pipeline(tmp_path)
            assert refreshed.head_sha == head and refreshed.mode == "full"
            assert imported_modules() == ["module:MyLib.Tools"]
            assert (await refresh_pipeline(tmp_path)).mode == "noop"
    finally:
        reset_settings()


@pytest.mark.parametrize("ts_lang", ["c", "cpp"])
@pytest.mark.parametrize(
    ("directive", "expected"),
    [
        ('#include "demo.h"', ["demo.h"]),
        ('# include "demo.h"', ["demo.h"]),
        ('#\tinclude\t"demo.h"', ["demo.h"]),
        ("# include <vector>", ["vector"]),
        ('# include "../lib/demo.h"', ["../lib/demo.h"]),
        ('# include "demo.h" // was #include "old.h"', ["demo.h"]),
        ('# include DEMO_HEADER // #include "old.h"', []),
    ],
)
def test_c_include_extraction_allows_space_after_hash(ts_lang, directive, expected):
    raw = directive.encode("utf-8")
    node = SimpleNamespace(start_byte=0, end_byte=len(raw))
    assert TreeSitterLanguageAdapter._extract_imports(ts_lang, node, raw) == expected


@pytest.mark.parametrize("filename", ["app.c", "app.cpp"])
def test_c_spaced_includes_source_and_index_regression(tmp_path: Path, filename: str) -> None:
    path = tmp_path / "src" / filename
    path.parent.mkdir(parents=True)
    path.write_text(
        '#include "plain.h"\n'
        "#ifdef USE_EXTRAS\n"
        '# include "spaced.h"\n'
        '#\tinclude "tabbed.h"\n'
        "#endif\n"
        "# include <vector>\n"
        '# include "../lib/relative.h"\n'
        '// # include "line_comment.h"\n'
        '/* # include "block_comment.h" */\n'
        '# define HEADER "defined.h"\n'
        '# pragma message "pragma.h"\n'
        "int main(void) { return 0; }\n",
        encoding="utf-8",
    )

    sem = analyze_source_file(tmp_path, path)
    assert sem.imports == [
        "plain.h",
        "src/plain.h",
        "spaced.h",
        "src/spaced.h",
        "tabbed.h",
        "src/tabbed.h",
        "vector",
        "src/vector",
        "../lib/relative.h",
    ]

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    import_targets = {e["to"] for e in graph["edges"] if e["type"] == "imports"}
    assert import_targets == {f"module:{name}" for name in sem.imports}


@pytest.mark.asyncio
async def test_refresh_adds_spaced_c_include_edge_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    """The first refresh must rebuild an index from before the fix, and the next one do nothing."""
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    (tmp_path / "app.c").write_text(
        '# include "demo.h"\nint main(void) { return 0; }\n', encoding="utf-8"
    )
    head = commit_workspace(tmp_path)

    def imported_modules() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "imports"]

    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    reset_settings()
    try:
        with monkeypatch.context() as old:
            old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v8")
            old.setattr(TreeSitterLanguageAdapter, "_extract_imports", staticmethod(lambda *_: []))
            assert (await refresh_pipeline(tmp_path)).overall_status == "success"
            assert imported_modules() == []

        refreshed = await refresh_pipeline(tmp_path)
        assert refreshed.head_sha == head and refreshed.mode == "full"
        assert imported_modules() == ["module:demo.h"]
        assert (await refresh_pipeline(tmp_path)).mode == "noop"
    finally:
        reset_settings()


def test_rust_use_tree_comments_preserve_neighbors_and_aliases(tmp_path: Path) -> None:
    from repobrain_engine.hub.module_grouping import (
        build_file_dependency_graph,
        load_module_files,
    )

    (tmp_path / "src" / "flags").mkdir(parents=True)
    (tmp_path / "src" / "flags" / "hiargs.rs").write_text(
        "pub struct HiArgs;\npub struct LowArgs;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "flags" / "defs.rs").write_text(
        "pub struct Flag;\n",
        encoding="utf-8",
    )
    main_rs = tmp_path / "src" / "main.rs"
    main_rs.write_text(
        "use crate::flags::{\n"
        "    // /* line comment mentioning block opener\n"
        "    hiargs::{HiArgs/* alias */as Args, /* // keeps neighbor */ LowArgs},\n"
        "    defs::Flag,\n"
        "};\n"
        "fn main() {}\n",
        encoding="utf-8",
    )

    sem = analyze_source_file(tmp_path, main_rs)
    expected_imports = [
        "crate::flags",
        "crate",
        "crate::flags::hiargs",
        "flags",
        "crate::flags::hiargs::HiArgs",
        "flags::hiargs",
        "crate::flags::hiargs::LowArgs",
        "crate::flags::defs::Flag",
        "crate::flags::defs",
        "flags::defs",
    ]
    assert sem.imports == expected_imports

    files = load_module_files(tmp_path / "src", tmp_path)
    dep_graph = build_file_dependency_graph(files, tmp_path)
    assert dep_graph["src/main.rs"] == {
        "src/flags/hiargs.rs",
        "src/flags/defs.rs",
    }

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    import_targets = [e["to"] for e in graph["edges"] if e["type"] == "imports"]
    assert import_targets == [f"module:{name}" for name in expected_imports]


@pytest.mark.asyncio
async def test_refresh_restores_nested_rust_use_tree_edges_at_same_commit(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    """The first refresh must rebuild an index from before the fix, and the next one do nothing."""
    from repobrain_engine.config import reset_settings
    from repobrain_engine.hub import incremental
    from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
    from repobrain_engine.hub.storage import knowledge_root

    (tmp_path / "src" / "flags").mkdir(parents=True)
    (tmp_path / "src" / "flags" / "hiargs.rs").write_text(
        "pub struct HiArgs;\npub struct LowArgs;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "flags" / "defs.rs").write_text(
        "pub struct Flag;\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "main.rs").write_text(
        "use crate::flags::{hiargs::{HiArgs/* alias */as Args, /* // stay */ LowArgs}, defs::Flag};\n"
        "fn main() {}\n",
        encoding="utf-8",
    )
    head = commit_workspace(tmp_path)

    def imported_modules() -> list[str]:
        graph = knowledge_root(tmp_path) / "knowledge_graph.json"
        edges = json.loads(graph.read_text(encoding="utf-8"))["edges"]
        return [edge["to"] for edge in edges if edge["type"] == "imports"]

    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    reset_settings()
    try:
        with monkeypatch.context() as old:
            old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v9")
            old.setattr(
                TreeSitterLanguageAdapter,
                "_extract_imports",
                staticmethod(lambda *_: ["crate::flags::{hiargs::{HiArgs"]),
            )
            assert (await refresh_pipeline(tmp_path)).overall_status == "success"
            assert imported_modules() == [
                "module:crate::flags::{hiargs::{HiArgs",
                "module:crate::flags::{hiargs",
                "module:flags::{hiargs",
            ]

        refreshed = await refresh_pipeline(tmp_path)
        assert refreshed.head_sha == head and refreshed.mode == "full"
        assert imported_modules() == [
            "module:crate::flags",
            "module:crate",
            "module:crate::flags::hiargs",
            "module:flags",
            "module:crate::flags::hiargs::HiArgs",
            "module:flags::hiargs",
            "module:crate::flags::hiargs::LowArgs",
            "module:crate::flags::defs::Flag",
            "module:crate::flags::defs",
            "module:flags::defs",
        ]
        assert (await refresh_pipeline(tmp_path)).mode == "noop"
    finally:
        reset_settings()
