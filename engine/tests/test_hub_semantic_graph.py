"""Tests for shared hub semantics across Python, Go, and fallback adapters."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from repobrain_engine.hub.knowledge_graph import build_knowledge_graph
from repobrain_engine.hub.language_adapters.go_adapter import GoLanguageAdapter
from repobrain_engine.hub.module_grouping import (
    build_file_dependency_graph,
    group_files,
    load_module_files,
)
from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
from repobrain_engine.hub.scanner import full_scan
from repobrain_engine.hub.semantic_index import (
    analyze_source_file,
    build_semantic_index,
)


def test_python_semantic_graph_preserves_imports_and_definitions(tmp_path: Path) -> None:
    """Python files should still emit semantic import and definition edges."""
    demo_dir = tmp_path / "demo"
    demo_dir.mkdir()
    (demo_dir / "__init__.py").write_text("", encoding="utf-8")
    (demo_dir / "service.py").write_text(
        "import os\n"
        "from typing import Iterable\n\n"
        "class Worker:\n"
        "    pass\n\n"
        "def run(items: Iterable[str]) -> int:\n"
        "    return len(list(items))\n",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    edges = graph["edges"]

    assert {"from": "file:demo/service.py", "to": "module:os", "type": "imports"} in edges
    assert {
        "from": "file:demo/service.py",
        "to": "module:typing",
        "type": "imports",
    } in edges
    assert {
        "from": "file:demo/service.py",
        "to": "symbol:demo/service.py:Worker",
        "type": "defines",
    } in edges
    assert {
        "from": "file:demo/service.py",
        "to": "symbol:demo/service.py:run",
        "type": "defines",
    } in edges


def test_python_adapter_resolves_relative_imports(tmp_path: Path) -> None:
    """Relative imports point at modules of the importing package."""
    path = tmp_path / "shop" / "orders" / "service.py"
    path.parent.mkdir(parents=True)
    _write_text(
        path,
        (
            "import json\n"
            "from . import pricing, stock as inventory\n"
            "from .models import Order\n"
            "from .. import settings\n"
            "from ..core.db import connect\n"
            "from ... import setup\n"
            "from ....outside import thing\n"
            "from shop.audit import log\n"
        ),
    )

    semantics = analyze_source_file(tmp_path, path)

    assert semantics.imports == [
        "json",
        "shop.orders.pricing",
        "shop.orders.stock",
        "shop.orders.models",
        "shop.settings",
        "shop.core.db",
        "setup",
        "outside",
        "shop.audit",
    ]


def test_python_relative_import_does_not_link_a_same_named_module(tmp_path: Path) -> None:
    """``from .models import X`` groups with its own package's models only."""
    for package in ("billing", "users"):
        (tmp_path / "app" / package).mkdir(parents=True)
        _write_text(tmp_path / "app" / package / "models.py", "class Model:\n    pass\n")
    _write_text(tmp_path / "app" / "billing" / "service.py", "from .models import Model\n")

    graph = build_file_dependency_graph(load_module_files(tmp_path / "app", tmp_path), tmp_path)

    assert graph["app/billing/service.py"] == {"app/billing/models.py"}


def test_go_adapter_extracts_package_imports_symbols_entrypoints_and_tests(
    tmp_path: Path,
) -> None:
    """Go adapter should capture package/imports/symbols/entrypoints/test relations."""
    _write_go_workspace(tmp_path)

    main_semantics = analyze_source_file(tmp_path, tmp_path / "main.go")
    service_semantics = analyze_source_file(
        tmp_path,
        tmp_path / "internal" / "service" / "service.go",
    )
    test_semantics = analyze_source_file(
        tmp_path,
        tmp_path / "internal" / "service" / "service_test.go",
    )

    assert main_semantics.package_name == "main"
    assert main_semantics.package_identity == "example.com/app"
    assert main_semantics.imports == ["fmt", "example.com/app/internal/service"]
    assert main_semantics.entrypoints == ["init", "main"]

    service_symbols = {symbol.name: symbol.kind for symbol in service_semantics.symbols}
    assert service_semantics.package_name == "service"
    assert service_semantics.package_identity == "example.com/app/internal/service"
    assert service_symbols["Service"] == "struct"
    assert service_symbols["Runner"] == "interface"
    assert service_symbols["NewService"] == "function"
    assert service_symbols["Run"] == "method"
    assert "## Methods" in service_semantics.signature_summary
    assert "func (s *Service) Run() error" in service_semantics.signature_summary

    assert test_semantics.is_test_file is True
    assert test_semantics.test_targets == ["example.com/app/internal/service"]


def test_go_adapter_keeps_each_signature_to_its_own_declaration(tmp_path: Path) -> None:
    """A signature must not swallow the declarations that follow it."""
    path = tmp_path / "store.go"
    _write_text(
        path,
        (
            "package store\n\n"
            "type ID int\n\n"
            "type Handler func(id ID) error\n\n"
            "type Empty struct{}\n\n"
            "type Store struct {\n\titems map[ID]string\n}\n\n"
            "func (s *Store) Len() int { return len(s.items) }\n\n"
            "func (s *Store) init() {}\n\n"
            "func Open(\n\tpath string,\n) (\n\t*Store, error,\n) {\n"
            "\ttype row struct {\n\t\tid ID\n\t}\n"
            "\treturn nil, nil\n}\n\n"
            "func init() {}\n"
        ),
    )

    semantics = analyze_source_file(tmp_path, path)

    assert [(symbol.name, symbol.signature) for symbol in semantics.symbols] == [
        ("ID", "type ID int"),
        ("Handler", "type Handler func(id ID) error"),
        ("Empty", "type Empty struct{}"),
        ("Store", "type Store struct {"),
        ("Len", "func (s *Store) Len() int { return len(s.items) }"),
        ("init", "func (s *Store) init() {}"),
        ("Open", "func Open(\n\tpath string,\n) (\n\t*Store, error,\n) {"),
        ("init", "func init() {}"),
    ]
    # Only the package-level init runs at startup, not the method.
    assert semantics.entrypoints == ["init"]


def test_go_adapter_keeps_indented_top_level_declarations(tmp_path: Path) -> None:
    """Indentation does not make a declaration local; an enclosing bracket does."""
    path = tmp_path / "receipt.go"
    _write_text(
        path,
        (
            "package shop\n\n"
            "  type Receipt struct{}\n"
            "\ttype Money int\n"
            "  func (r Receipt) Total() Money {\n"
            "type local struct{}\n"
            '\ts, c, t := "}", \'}\', `\n}\ntype text struct{}\n`\n'
            "\t// }\n"
            "\t/* }\ntype comment struct{} */\n"
            "\ttype row struct{}\n"
            "\treturn 0\n"
            "  }\n"
            "/*\ntype hidden struct{}\n*/\n"
            "var help = `\ntype example struct{}\n`\n"
            "  func Print() {}\n"
        ),
    )

    semantics = analyze_source_file(tmp_path, path)

    assert [(symbol.qualified_name, symbol.signature) for symbol in semantics.symbols] == [
        ("Receipt", "type Receipt struct{}"),
        ("Money", "type Money int"),
        ("Receipt.Total", "func (r Receipt) Total() Money {"),
        ("Print", "func Print() {}"),
    ]


def test_go_adapter_ignores_brackets_outside_the_signature(tmp_path: Path) -> None:
    """Brackets in comments, literals and bodies do not extend a signature."""
    path = tmp_path / "parse.go"
    _write_text(
        path,
        (
            "package shop\n\n"
            "func Parse() { // input starts with '['\n}\n"
            "func Next() {\n}\n"
            "type Other int\n"
            "type Open struct { /* ( */\n}\n"
            "func Run() { call(\n1)\n}\n"
            'func Quote() { println("(["\n)}\n'
            "func Wide(\n\ta int, // first (of two\n\tb int, /* ] */\n) int {\n\treturn a\n}\n"
            "type Last int\n"
        ),
    )

    symbols = analyze_source_file(tmp_path, path).symbols

    assert [symbol.name for symbol in symbols] == [
        "Parse",
        "Next",
        "Other",
        "Open",
        "Run",
        "Quote",
        "Wide",
        "Last",
    ]
    assert [symbol.signature for symbol in symbols][:3] == [
        "func Parse() { // input starts with '['",
        "func Next() {",
        "type Other int",
    ]
    assert not any("Last" in symbol.signature for symbol in symbols[:-1])
    assert "b int" in symbols[6].signature


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        ("import (", ")"),
        ("import ( // standard", ")"),
        ("import (", ') // end of "standard" imports'),
        ("import (// standard", ")// end of imports"),
    ],
    ids=["plain", "opening-comment", "closing-comment", "both-comments"],
)
def test_go_import_block_delimiter_comments(
    tmp_path: Path, opening: str, closing: str,
) -> None:
    """Line comments on import delimiters must not change extracted imports."""
    source = tmp_path / "main.go"
    source.write_text(
        'package main\n\n'
        'import "net/http"\n'
        f'{opening}\n'
        '    "fmt"\n'
        '    // "not-an-import"\n'
        '    "strings"\n'
        '    "fmt"\n'
        f'{closing}\n'
        'import "os"\n\n'
        'func main() {\n'
        '    fmt.Println("hello")\n'
        '}\n',
        encoding="utf-8",
    )

    semantics = analyze_source_file(tmp_path, source)

    assert semantics.imports == ["net/http", "fmt", "strings", "os"]


def test_go_adapter_recognizes_package_declarations_with_trailing_comments(
    tmp_path: Path,
) -> None:
    """A trailing ``//`` comment must not hide the Go package declaration."""
    (tmp_path / "go.mod").write_text("module example.com/commented\n\ngo 1.22\n", encoding="utf-8")
    (tmp_path / "main.go").write_text(
        "package main // sample\nfunc main() {}\n",
        encoding="utf-8",
    )
    (tmp_path / "worker.go").write_text(
        "package worker // non-main package\nfunc Run() {}\n",
        encoding="utf-8",
    )
    (tmp_path / "plain.go").write_text(
        "package plain\nfunc Plain() {}\n",
        encoding="utf-8",
    )
    (tmp_path / "comment_only.go").write_text(
        "// package main\nfunc main() {}\n",
        encoding="utf-8",
    )

    commented_main = analyze_source_file(tmp_path, tmp_path / "main.go")
    assert commented_main.package_name == "main"
    assert "main" in commented_main.entrypoints

    commented_worker = analyze_source_file(tmp_path, tmp_path / "worker.go")
    assert commented_worker.package_name == "worker"
    assert commented_worker.symbols[0].name == "Run"

    plain = analyze_source_file(tmp_path, tmp_path / "plain.go")
    assert plain.package_name == "plain"

    comment_only = analyze_source_file(tmp_path, tmp_path / "comment_only.go")
    assert comment_only.package_name is None
    assert "main" not in comment_only.entrypoints


def test_typescript_adapter_extracts_imports_symbols_and_tests(tmp_path: Path) -> None:
    """TS/JS adapter should capture imports, exported symbols, and test metadata."""
    _write_text(
        tmp_path / "src" / "components" / "widget.tsx",
        (
            'import React from "react";\n'
            'import type { User } from "./types";\n'
            'import "./setup";\n'
            'const lazy = () => import("../plugins/lazy");\n'
            'const toolkit = require("@scope/toolkit");\n'
            'export { helper } from "./helper";\n\n'
            "export interface WidgetProps extends Record<string, unknown> {\n"
            "    user: User;\n"
            "}\n\n"
            "export type WidgetMode = 'compact' | 'full';\n\n"
            "export enum WidgetKind {\n"
            "    Card = 'card',\n"
            "}\n\n"
            "export async function loadWidget(id: string): Promise<User> {\n"
            "    return toolkit.load(id);\n"
            "}\n\n"
            "export class WidgetCard extends React.Component<WidgetProps> {}\n\n"
            "export const WidgetBadge = ({ user }: WidgetProps) => <span>{user.id}</span>;\n"
            "export let widgetVersion = '1';\n"
            "export var legacyWidget = true;\n"
        ),
    )
    _write_text(
        tmp_path / "src" / "components" / "widget.test.tsx",
        (
            'import { WidgetBadge } from "./widget";\n\n'
            "describe('WidgetBadge', () => {\n"
            "    it('renders', () => WidgetBadge);\n"
            "});\n"
        ),
    )

    semantics = analyze_source_file(
        tmp_path,
        tmp_path / "src" / "components" / "widget.tsx",
    )
    test_semantics = analyze_source_file(
        tmp_path,
        tmp_path / "src" / "components" / "widget.test.tsx",
    )

    assert semantics.language == "TypeScript (React)"
    assert semantics.adapter_name == "typescript"
    assert set(semantics.imports) == {
        "react",
        "src/components/types",
        "src/components/setup",
        "src/plugins/lazy",
        "@scope/toolkit",
        "src/components/helper",
    }
    assert semantics.package_identity == "src/components/widget"
    assert "src/components/widget" in semantics.provided_modules
    assert "components/widget" in semantics.provided_modules

    symbols = {symbol.name: symbol.kind for symbol in semantics.symbols}
    assert symbols == {
        "WidgetProps": "interface",
        "WidgetMode": "type",
        "WidgetKind": "enum",
        "loadWidget": "function",
        "WidgetCard": "class",
        "WidgetBadge": "constant",
        "widgetVersion": "variable",
        "legacyWidget": "variable",
    }
    assert "## Imports" in semantics.signature_summary
    assert "## Functions" in semantics.signature_summary
    assert "export async function loadWidget" in semantics.signature_summary

    assert test_semantics.is_test_file is True
    assert test_semantics.test_targets == ["src/components/widget"]


@pytest.mark.parametrize("extension", ["ts", "js"])
def test_ts_js_index_ignores_declarations_in_comments_and_template_text(tmp_path: Path, extension: str) -> None:
    path = tmp_path / f"main.{extension}"
    _write_text(
        path,
        'import dep from "./dep";\n'
        "/*\n"
        "export function commentExample() {}\n"
        "class CommentExample {}\n"
        "*/\n"
        "const guide = `\n"
        "export function templateExample() {}\n"
        "class TemplateExample {}`;\n"
        "export function main() { return dep; }\n"
        "class RealClass {}\n"
        "if (import.meta.main) main();\n",
    )

    [record] = build_semantic_index(tmp_path).files

    assert [(symbol.name, symbol.line) for symbol in record.symbols] == [("main", 9), ("RealClass", 10)]
    assert record.imports == ["dep"]
    assert record.entrypoints == ["main"]
    assert "export function main()" in record.symbols[0].signature
    assert "class RealClass" in record.signature_summary
    assert "Example" not in record.signature_summary and "example" not in record.signature_summary


def test_javascript_adapter_extracts_commonjs_and_export_symbols(tmp_path: Path) -> None:
    """JS files should use the TS/JS adapter instead of generic fallback."""
    _write_text(
        tmp_path / "src" / "index.js",
        (
            'const fs = require("node:fs");\n'
            'const worker = require("./worker");\n'
            'export { createThing } from "./thing";\n'
            "export function main() {\n"
            "    return worker.run(fs);\n"
            "}\n"
            "export class App {}\n"
            "export const VERSION = '1';\n"
        ),
    )

    semantics = analyze_source_file(tmp_path, tmp_path / "src" / "index.js")

    assert semantics.language == "JavaScript"
    assert semantics.adapter_name == "typescript"
    assert semantics.imports == ["node:fs", "src/worker", "src/thing"]
    assert {symbol.name: symbol.kind for symbol in semantics.symbols} == {
        "main": "function",
        "App": "class",
        "VERSION": "constant",
    }


def test_typescript_adapter_reads_generators_and_every_base(tmp_path: Path) -> None:
    """Heritage clauses are split into single bases, also after generic parameters."""
    path = tmp_path / "shapes.ts"
    _write_text(
        path,
        (
            "export class Circle extends Shape implements Drawable, Sized<A, B> {\n}\n"
            "class Point implements Drawable {\n}\n"
            "export class Box<T extends Record<string, () => void>> extends Base<T> {\n}\n"
            "export interface Tree<T extends Node<T>> extends Base<T>, Sized {\n}\n"
            "class View extends React.Component<{ title: string }> implements Drawable {\n}\n"
            "class Pick extends Base<T extends Foo ? A : B> implements Sized {\n}\n"
            "class Mixed extends mix({ a: 1 }, B), extendsLike.Base {\n}\n"
            "class Long extends React.Component<{\n  title: string;\n}> {\n}\n"
            "export interface Price$ extends Money {\n}\n"
            "class Line$ extends Order$ implements Row$ {\n}\n"
            "class $ extends extends$ {\n}\n"
            "class Plain {\n}\n"
            "export default class extends Shape {\n}\n"
            "export function* walk(tree: Tree) {\n}\n"
            "export async function* stream<T>() {\n}\n"
            "function *list() {\n}\n"
            "function*each() {\n}\n"
            "function$(1);\n"
            "function$helper(x);\n"
            "class Last extends$ {\n}\n"
        ),
    )

    semantics = analyze_source_file(tmp_path, path)

    assert [(symbol.kind, symbol.name, symbol.bases) for symbol in semantics.symbols] == [
        ("class", "Circle", ["Shape", "Drawable", "Sized<A, B>"]),
        ("class", "Point", ["Drawable"]),
        ("class", "Box", ["Base<T>"]),
        ("interface", "Tree", ["Base<T>", "Sized"]),
        ("class", "View", ["React.Component<{ title: string }>", "Drawable"]),
        ("class", "Pick", ["Base<T extends Foo ? A : B>", "Sized"]),
        ("class", "Mixed", ["mix({ a: 1 }, B)", "extendsLike.Base"]),
        ("class", "Long", ["React.Component"]),
        ("interface", "Price$", ["Money"]),
        ("class", "Line$", ["Order$", "Row$"]),
        ("class", "$", ["extends$"]),
        ("class", "Plain", []),
        ("function", "walk", []),
        ("function", "stream", []),
        ("function", "list", []),
        ("function", "each", []),
        ("class", "Last", []),
    ]


def test_typescript_adapter_keeps_names_that_end_in_a_dollar_sign(tmp_path: Path) -> None:
    """Types, enums and constants keep a trailing "$" as well."""
    path = tmp_path / "names.ts"
    _write_text(
        path,
        "export type Id$ = string;\nexport enum Kind$ { A }\nexport const enum Flag$ { A }\n"
        "export const total$ = 1;\n",
    )

    names = [symbol.name for symbol in analyze_source_file(tmp_path, path).symbols]

    assert names == ["Id$", "Kind$", "Flag$", "total$"]


def test_typescript_adapter_ignores_import_like_text_inside_strings(
    tmp_path: Path,
) -> None:
    """Import-like text inside strings should not create dependency edges."""
    _write_text(
        tmp_path / "src" / "strings.ts",
        (
            'const fakeRequire = "require(\\"not-a-real-module\\")";\n'
            "const fakeDynamic = 'import(\"also-fake\")';\n"
            "const fakeStatic = `import { nope } from \"template-fake\"`;\n"
            "const fakeExport = 'export { nope } from \"export-fake\"';\n"
            'import { real } from "./real";\n'
            'const lazy = import("./lazy");\n'
            'const toolkit = require("@scope/real");\n'
        ),
    )

    semantics = analyze_source_file(tmp_path, tmp_path / "src" / "strings.ts")

    assert semantics.imports == ["src/real", "src/lazy", "@scope/real"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param('  import "./setup";\n', ["src/setup"], id="spaces"),
        pytest.param('\timport "./setup";\n', ["src/setup"], id="tab"),
        pytest.param('\nimport "./setup";\n', ["src/setup"], id="blank-line"),
        pytest.param('\r\nimport "./setup";\r\n', ["src/setup"], id="crlf-blank-line"),
        pytest.param('// startup\nimport "./setup";\n', ["src/setup"], id="line-comment"),
        pytest.param('/* startup */ import "./setup";\n', ["src/setup"], id="block-comment"),
        pytest.param(
            '/*\n * startup\n */\n\nimport "./setup";\n',
            ["src/setup"],
            id="multi-line-comment",
        ),
        pytest.param(
            'import { start } from "./start";\n\n'
            'import "./setup";\n\n'
            '// patches\nimport "./polyfill";\n\n'
            'import "./setup";\n',
            ["src/start", "src/setup", "src/polyfill"],
            id="source-order-without-duplicates",
        ),
        pytest.param(
            'import "./setup"\n\nimport "./polyfill"\nimport React from "react"\n',
            ["src/setup", "src/polyfill", "react"],
            id="source-order-without-semicolons",
        ),
    ],
)
def test_typescript_adapter_reads_side_effect_imports_after_blank_space(
    tmp_path: Path, source: str, expected: list[str]
) -> None:
    """Indentation, blank lines and comments should not hide a side-effect import."""
    # Bytes, so that the CRLF case reaches the adapter as written.
    main = tmp_path / "src" / "main.ts"
    main.parent.mkdir(parents=True)
    main.write_bytes(source.encode("utf-8"))

    assert analyze_source_file(tmp_path, main).imports == expected


def test_typescript_adapter_ignores_side_effect_imports_outside_code(tmp_path: Path) -> None:
    """Blank space must not turn quoted or commented import text into edges."""
    main = tmp_path / "src" / "main.ts"
    _write_text(
        main,
        (
            "const sample = `\n\n"
            '  import "./template-fake";\n'
            "`;\n\n"
            '  // import "./line-comment-fake";\n\n'
            "/*\n\n"
            '  import "./block-comment-fake";\n'
            "*/\n\n"
            '  import "./real";\n'
        ),
    )

    assert analyze_source_file(tmp_path, main).imports == ["src/real"]


def test_go_knowledge_graph_contains_semantic_edges(tmp_path: Path) -> None:
    """A Go workspace should contribute non-zero semantic graph edges."""
    _write_go_workspace(tmp_path)

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    edges = graph["edges"]
    nodes = graph["nodes"]

    assert graph["summary"]["semantic_edges"] > 0
    assert {
        "from": "file:main.go",
        "to": "module:example.com/app",
        "type": "declares_package",
    } in edges
    assert {
        "from": "file:main.go",
        "to": "module:example.com/app/internal/service",
        "type": "imports",
    } in edges
    assert {
        "from": "file:internal/service/service.go",
        "to": "symbol:internal/service/service.go:Service.Run",
        "type": "defines",
    } in edges
    assert any(
        node.get("id") == "symbol:internal/service/service.go:Service.Run"
        and node.get("type") == "method"
        for node in nodes
    )


def test_typescript_knowledge_graph_contains_adapter_summary_and_import_edges(
    tmp_path: Path,
) -> None:
    """A TS workspace should contribute adapter diagnostics and import edges."""
    _write_text(
        tmp_path / "src" / "types.ts",
        "export interface User { id: string }\n",
    )
    _write_text(
        tmp_path / "src" / "service.ts",
        (
            'import { User } from "./types";\n\n'
            'import "./setup";\n\n'
            "export function loadUser(id: string): User {\n"
            "    return { id };\n"
            "}\n"
        ),
    )

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    edges = graph["edges"]

    assert graph["summary"]["semantic_adapters"] == {"typescript": 2}
    assert graph["summary"]["generic_fallback_file_count"] == 0
    assert {
        "from": "file:src/service.ts",
        "to": "module:src/types",
        "type": "imports",
    } in edges
    assert {
        "from": "file:src/service.ts",
        "to": "module:src/setup",
        "type": "imports",
    } in edges
    assert {
        "from": "file:src/service.ts",
        "to": "symbol:src/service.ts:loadUser",
        "type": "defines",
    } in edges


def test_knowledge_graph_defaults_to_full_file_coverage(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Default graph construction should not truncate scanned source files."""
    source_count = 505
    pkg_dir = tmp_path / "pkg"
    pkg_dir.mkdir()
    for index in range(source_count):
        _write_text(
            pkg_dir / f"mod_{index:03d}.py",
            f"def func_{index:03d}() -> int:\n    return {index}\n",
        )

    monkeypatch.delenv("RB_KNOWLEDGE_GRAPH_FILE_LIMIT", raising=False)
    monkeypatch.delenv("RB_SEMANTIC_FILE_LIMIT", raising=False)

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    node_ids = {node["id"] for node in graph["nodes"] if isinstance(node, dict)}

    assert graph["summary"]["semantic_files"] == source_count
    assert "file:pkg/mod_504.py" in node_ids
    assert "symbol:pkg/mod_504.py:func_504" in node_ids


def test_knowledge_graph_file_limits_remain_configurable(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Operators can still opt into bounded graph construction."""
    for index in range(5):
        _write_text(
            tmp_path / f"mod_{index}.py",
            f"def func_{index}() -> int:\n    return {index}\n",
        )

    monkeypatch.setenv("RB_KNOWLEDGE_GRAPH_FILE_LIMIT", "3")
    monkeypatch.setenv("RB_SEMANTIC_FILE_LIMIT", "2")

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    node_ids = {node["id"] for node in graph["nodes"] if isinstance(node, dict)}
    file_node_ids = {node_id for node_id in node_ids if node_id.startswith("file:")}
    symbol_node_ids = {node_id for node_id in node_ids if node_id.startswith("symbol:")}

    assert graph["summary"]["semantic_files"] == 2
    assert len(file_node_ids) == 3
    assert len(symbol_node_ids) == 2


@pytest.mark.parametrize(
    "module_line",
    [
        "module example.com/app // Deprecated: use example.com/app/v2 instead.",
        "module example.com/app// comment",
        'module "example.com/app"',
        "module `example.com/app` // quoted",
        "module\texample.com/app",
        r'module "example.com/\x61pp" // note',
        r'module "example.com/\141\u0070\U00000070"',
    ],
)
def test_go_module_path_is_read_from_every_module_line_form(
    tmp_path: Path, module_line: str
) -> None:
    """Imports of the module's own packages must resolve however go.mod names it."""
    (tmp_path / "go.mod").write_text(f"{module_line}\n\ngo 1.22\n", encoding="utf-8")
    _write_text(tmp_path / "repo" / "store.go", "package repo\n\ntype Store struct{}\n")
    _write_text(
        tmp_path / "service" / "handler.go",
        'package service\n\nimport "example.com/app/repo"\n\nvar _ repo.Store\n',
    )

    store = analyze_source_file(tmp_path, tmp_path / "repo" / "store.go")
    handler = analyze_source_file(tmp_path, tmp_path / "service" / "handler.go")

    assert store.package_identity == "example.com/app/repo"
    assert handler.package_identity == "example.com/app/service"
    assert handler.imports == [store.package_identity]


def test_go_import_literals_preserve_order_and_ignore_non_imports(tmp_path: Path) -> None:
    source = tmp_path / "main.go"
    _write_text(
        source,
        'package main\n'
        'import client `example.com/app/client`\n'
        '// import `example.com/ignored`\n'
        'import (\n'
        '    "fmt"\n'
        '    /* `example.com/comment` */\n'
        '    _ `example.com/app/driver` // "not/a/path"\n'
        '    . `strings`\n'
        '    "example.com/app/client"\n'
        ')\n'
        'var example = `\nimport "example.com/inside-string"\n`\n'
        '/*\nimport `example.com/inside-comment`\n*/\n',
    )
    assert analyze_source_file(tmp_path, source).imports == [
        "example.com/app/client", "fmt", "example.com/app/driver", "strings",
    ]


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("literal", ['"example.com/app/repo"', "`example.com/app/repo`"])
@pytest.mark.parametrize("alias", ["", "repo", "库", "π٢"])
def test_go_import_edge_targets_workspace_package_when_module_line_has_comment(
    tmp_path: Path, grouped: bool, literal: str, alias: str,
) -> None:
    """The import edge must reach the package in the workspace, not an orphan module."""
    spec = f"{alias} {literal}" if alias else literal
    declaration = f"import (\n    {spec}\n)" if grouped else f"import {spec}"
    qualifier = alias or "repo"
    _write_text(
        tmp_path / "go.mod",
        "module example.com/app // Deprecated: use example.com/app/v2 instead.\n\ngo 1.22\n",
    )
    _write_text(tmp_path / "repo" / "store.go", "package repo\n\ntype Store struct{}\n")
    _write_text(
        tmp_path / "service" / "handler.go",
        f"package service\n\n{declaration}\n\nvar _ {qualifier}.Store\n",
    )

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))
    edges = graph["edges"]

    assert {
        "from": "file:repo/store.go",
        "to": "module:example.com/app/repo",
        "type": "declares_package",
    } in edges
    assert [
        edge["to"]
        for edge in edges
        if edge["from"] == "file:service/handler.go" and edge["type"] == "imports"
    ] == ["module:example.com/app/repo"]
    assert {
        node["id"] for node in graph["nodes"] if node["id"].startswith("module:")
    } == {"module:example.com/app/repo", "module:example.com/app/service"}


def test_go_module_grouping_uses_semantic_package_and_import_signals(
    tmp_path: Path,
) -> None:
    """Go grouping should keep package peers and imported packages together."""
    (tmp_path / "go.mod").write_text("module example.com/app\n\ngo 1.22\n", encoding="utf-8")
    _write_text(
        tmp_path / "internal" / "service" / "handler.go",
        (
            "package service\n\n"
            'import "example.com/app/internal/repo"\n\n'
            "type Handler struct{}\n\n"
            "func NewHandler() *Handler { return &Handler{} }\n\n"
            + ("// semantic padding\n" * 220)
        ),
    )
    _write_text(
        tmp_path / "internal" / "service" / "types.go",
        (
            "package service\n\n"
            "type Config struct{}\n\n"
            "func DefaultConfig() Config { return Config{} }\n\n"
            + ("// semantic padding\n" * 220)
        ),
    )
    _write_text(
        tmp_path / "internal" / "repo" / "store.go",
        (
            "package repo\n\n"
            "type Store struct{}\n\n"
            "func NewStore() *Store { return &Store{} }\n\n"
            + ("// semantic padding\n" * 220)
        ),
    )
    _write_text(
        tmp_path / "internal" / "logger" / "logger.go",
        "package logger\n\nfunc Log() {}\n",
    )

    files = load_module_files(tmp_path / "internal", tmp_path)
    groups = group_files(files, tmp_path, token_budget=3400)
    group_paths = [sorted(source_file.rel_path for source_file in group.files) for group in groups]

    assert any(
        {
            "internal/service/handler.go",
            "internal/service/types.go",
            "internal/repo/store.go",
        }.issubset(set(paths))
        for paths in group_paths
    )


def test_mixed_language_workspace_builds_stable_semantic_graph(tmp_path: Path) -> None:
    """Mixed Python and Go workspaces should produce stable graph output."""
    (tmp_path / "app.py").write_text(
        "from service import run\n\n\ndef main() -> None:\n    run()\n",
        encoding="utf-8",
    )
    _write_go_workspace(tmp_path, include_python=False)

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))

    assert "Python" in graph["summary"]["languages"]
    assert "Go" in graph["summary"]["languages"]
    assert graph["summary"]["semantic_edges"] > 0
    assert any(node.get("id") == "module:service" for node in graph["nodes"])
    assert any(
        node.get("id") == "module:example.com/app/internal/service"
        for node in graph["nodes"]
    )


def test_unsupported_language_semantics_degrade_gracefully(tmp_path: Path) -> None:
    """Unsupported languages should load and group without semantic crashes."""
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source_path = source_dir / "Main.scala"
    source_path.write_text(
        "object Main {\n  def run(): Unit = println(\"hi\")\n}\n",
        encoding="utf-8",
    )

    semantics = analyze_source_file(tmp_path, source_path)
    files = load_module_files(source_dir, tmp_path)
    groups = group_files(files, tmp_path, token_budget=10)

    assert semantics.language == "Unknown"
    assert semantics.signature_summary.startswith("# Summary from src/Main.scala")
    assert len(files) == 1
    assert len(groups) == 1
    assert groups[0].files[0].rel_path == "src/Main.scala"


def test_realistic_go_refresh_pipeline_emits_semantic_diagnostics(
    tmp_path: Path,
    monkeypatch,
    commit_workspace,
) -> None:
    """Realistic Go layouts should emit stable diagnostics through refresh_pipeline."""
    _write_realistic_go_refresh_workspace(tmp_path)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    commit_workspace(tmp_path)

    status = asyncio.run(refresh_pipeline(tmp_path))
    from repobrain_engine.hub.storage import knowledge_root

    graph = json.loads((knowledge_root(tmp_path) / "knowledge_graph.json").read_text(encoding="utf-8"))

    assert status.overall_status == "success"
    assert graph["schema"] == "repobrain-knowledge-graph-v2"
    assert graph["summary"]["semantic_files"] == 6
    assert graph["summary"]["semantic_files_by_language"] == {"Go": 6}
    assert graph["summary"]["semantic_adapters"] == {"go": 6}
    assert graph["summary"]["semantic_edges_by_type"] == {
        "declares_package": 6,
        "defines": 12,
        "entrypoint": 2,
        "imports": 7,
        "tests": 1,
    }
    assert graph["diagnostics"]["generic_fallback_files"] == []
    assert any(
        node.get("id") == "file:internal/service/service.go"
        and node.get("semantic_adapter") == "go"
        and node.get("semantic_package_identity") == "example.com/realgo/internal/service"
        for node in graph["nodes"]
    )


def test_mixed_language_refresh_pipeline_normalizes_nested_go_modules(
    tmp_path: Path,
    monkeypatch,
    commit_workspace,
) -> None:
    """Mixed-language refresh should normalize nested Go module identities correctly."""
    _write_mixed_language_refresh_workspace(tmp_path)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")
    commit_workspace(tmp_path)

    status = asyncio.run(refresh_pipeline(tmp_path))
    from repobrain_engine.hub.storage import knowledge_root

    graph = json.loads((knowledge_root(tmp_path) / "knowledge_graph.json").read_text(encoding="utf-8"))
    node_ids = {node["id"] for node in graph["nodes"] if isinstance(node, dict)}
    import_edges = [edge for edge in graph["edges"] if isinstance(edge, dict) and edge.get("type") == "imports"]

    assert status.overall_status == "success"
    assert graph["summary"]["semantic_files_by_language"] == {"Go": 2, "Python": 3}
    assert "module:example.com/mixed/goapp/internal/worker" in node_ids
    assert "module:example.com/mixed/goapp/goapp/internal/worker" not in node_ids
    assert {
        "from": "file:goapp/cmd/app/main.go",
        "to": "module:example.com/mixed/goapp/internal/worker",
        "type": "imports",
    } in import_edges

    files = load_module_files(tmp_path / "goapp", tmp_path)
    groups = group_files(files, tmp_path, token_budget=4000)
    assert len(groups) == 1
    assert sorted(source_file.rel_path for source_file in groups[0].files) == [
        "goapp/cmd/app/main.go",
        "goapp/internal/worker/worker.go",
    ]


def test_generic_fallback_files_appear_in_graph_diagnostics(tmp_path: Path) -> None:
    """Graph diagnostics should expose files that fell back to the generic adapter."""
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "Main.scala").write_text(
        "object Main {\n  def run(): Unit = println(\"hi\")\n}\n",
        encoding="utf-8",
    )

    graph = build_knowledge_graph(tmp_path, full_scan(tmp_path))

    assert graph["summary"]["generic_fallback_file_count"] == 1
    assert graph["diagnostics"]["generic_fallback_files"] == ["src/Main.scala"]
    assert any(
        node.get("id") == "file:src/Main.scala"
        and node.get("semantic_adapter") == "generic"
        and node.get("generic_fallback") is True
        for node in graph["nodes"]
    )


def _write_go_workspace(tmp_path: Path, *, include_python: bool = True) -> None:
    """Create a small Go workspace fixture for semantic analysis."""
    (tmp_path / "go.mod").write_text("module example.com/app\n\ngo 1.22\n", encoding="utf-8")
    _write_text(
        tmp_path / "main.go",
        (
            "package main\n\n"
            "import (\n"
            '    "fmt"\n'
            '    "example.com/app/internal/service"\n'
            ")\n\n"
            "func init() {}\n\n"
            "func main() {\n"
            "    fmt.Println(service.NewService())\n"
            "}\n"
        ),
    )
    _write_text(
        tmp_path / "internal" / "service" / "service.go",
        (
            "package service\n\n"
            "type Service struct{}\n\n"
            "type Runner interface {\n"
            "    Run() error\n"
            "}\n\n"
            "func NewService() *Service { return &Service{} }\n\n"
            "func (s *Service) Run() error { return nil }\n"
        ),
    )
    _write_text(
        tmp_path / "internal" / "service" / "service_test.go",
        (
            "package service_test\n\n"
            'import "testing"\n\n'
            "func TestRun(t *testing.T) {}\n"
        ),
    )
    if include_python:
        (tmp_path / "placeholder.py").write_text("def keep_python() -> None:\n    pass\n", encoding="utf-8")


def _write_realistic_go_refresh_workspace(tmp_path: Path) -> None:
    """Create a realistic Go workspace fixture for refresh validation."""
    (tmp_path / "go.mod").write_text("module example.com/realgo\n\ngo 1.22\n", encoding="utf-8")
    _write_text(
        tmp_path / "cmd" / "api" / "main.go",
        (
            "package main\n\n"
            "import (\n"
            '    "log"\n'
            '    "example.com/realgo/internal/httpserver"\n'
            '    "example.com/realgo/pkg/version"\n'
            ")\n\n"
            "func init() {}\n\n"
            "func main() {\n"
            "    log.Println(version.String())\n"
            "    httpserver.Start()\n"
            "}\n"
        ),
    )
    _write_text(
        tmp_path / "internal" / "httpserver" / "server.go",
        (
            "package httpserver\n\n"
            "import (\n"
            '    "example.com/realgo/internal/service"\n'
            ")\n\n"
            "func Start() error {\n"
            "    svc := service.NewService()\n"
            "    return svc.Run()\n"
            "}\n"
        ),
    )
    _write_text(
        tmp_path / "internal" / "service" / "service.go",
        (
            "package service\n\n"
            'import "example.com/realgo/internal/repo"\n\n'
            "type Service struct {\n"
            "    store *repo.Store\n"
            "}\n\n"
            "type Runner interface {\n"
            "    Run() error\n"
            "}\n\n"
            "func NewService() *Service {\n"
            "    return &Service{store: repo.NewStore()}\n"
            "}\n\n"
            "func (s *Service) Run() error {\n"
            "    return s.store.Ping()\n"
            "}\n"
        ),
    )
    _write_text(
        tmp_path / "internal" / "service" / "service_test.go",
        (
            "package service_test\n\n"
            "import (\n"
            '    "testing"\n'
            '    "example.com/realgo/internal/service"\n'
            ")\n\n"
            "func TestNewService(t *testing.T) {\n"
            "    if service.NewService() == nil {\n"
            "        t.Fatal(\"expected service\")\n"
            "    }\n"
            "}\n"
        ),
    )
    _write_text(
        tmp_path / "internal" / "repo" / "store.go",
        (
            "package repo\n\n"
            "type Store struct{}\n\n"
            "func NewStore() *Store { return &Store{} }\n\n"
            "func (s *Store) Ping() error { return nil }\n"
        ),
    )
    _write_text(
        tmp_path / "pkg" / "version" / "version.go",
        'package version\n\nfunc String() string { return "dev" }\n',
    )


def _write_mixed_language_refresh_workspace(tmp_path: Path) -> None:
    """Create a mixed Python and nested-Go workspace fixture."""
    (tmp_path / "pyapp").mkdir(parents=True, exist_ok=True)
    (tmp_path / "goapp").mkdir(parents=True, exist_ok=True)
    (tmp_path / "goapp" / "go.mod").write_text(
        "module example.com/mixed/goapp\n\ngo 1.22\n",
        encoding="utf-8",
    )
    (tmp_path / "pyapp" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pyapp" / "helpers.py").write_text(
        'def helper() -> str:\n    return "ok"\n',
        encoding="utf-8",
    )
    (tmp_path / "pyapp" / "service.py").write_text(
        "from pyapp.helpers import helper\n\n"
        "class Service:\n"
        "    pass\n\n"
        "def run() -> str:\n"
        "    return helper()\n",
        encoding="utf-8",
    )
    _write_text(
        tmp_path / "goapp" / "cmd" / "app" / "main.go",
        (
            "package main\n\n"
            'import "example.com/mixed/goapp/internal/worker"\n\n'
            "func main() { worker.Run() }\n"
        ),
    )
    _write_text(
        tmp_path / "goapp" / "internal" / "worker" / "worker.go",
        "package worker\n\nfunc Run() error { return nil }\n",
    )


def _write_text(path: Path, content: str) -> None:
    """Write a text fixture file, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_python_adapter_keeps_whole_signatures(tmp_path: Path) -> None:
    """A definition that spans several lines keeps its parameters and return type."""
    path = tmp_path / "jobs.py"
    _write_text(
        path,
        (
            "def run(\n    name: str,  # :)\n    sep: str = \"):\",\n    key=lambda x: x,\n"
            ") -> dict[str, int]:\n    return {}\n\n"
            "def short(a: int) -> int: return a\n\n"
            "class Job(\n    Base,\n):\n"
            "    async def wait(\n        self,\n        seconds: float,\n    ) -> None:\n        pass\n"
        ),
    )

    semantics = analyze_source_file(tmp_path, path)

    run = 'def run(\n    name: str,  # :)\n    sep: str = "):",\n    key=lambda x: x,\n) -> dict[str, int]:'
    assert [symbol.signature for symbol in semantics.symbols] == [
        run,
        "def short(a: int) -> int: return a",
        "class Job(\n    Base,\n):",
    ]
    assert run in semantics.signature_summary
    assert (
        "    async def wait(\n        self,\n        seconds: float,\n    ) -> None:"
        in semantics.signature_summary
    )


@pytest.mark.parametrize("separator", ["\x0b", "\x0c", "\x1c", "\x85", "\u2028", "\u2029"])
def test_python_adapter_splits_lines_like_the_parser(tmp_path: Path, separator: str) -> None:
    """Characters that only str.splitlines treats as line breaks must not shift signatures."""
    path = tmp_path / "text.py"
    _write_text(
        path,
        (
            f'TEXT = """a{separator}b\n"""\n\n'
            f'def split(sep="{separator}"):\n    return sep\n\n'
            "class Page:\n    def number(self) -> int:\n        return 1\n"
        ),
    )

    semantics = analyze_source_file(tmp_path, path)

    assert [symbol.signature for symbol in semantics.symbols] == [
        f'def split(sep="{separator}"):',
        "class Page:",
    ]
    assert "    def number(self) -> int:" in semantics.signature_summary


def test_python_adapter_keeps_a_lambda_in_the_return_annotation(tmp_path: Path) -> None:
    """The colon of a lambda does not end the signature."""
    path = tmp_path / "annotations.py"
    nested = "def nested() -> lambda x=lambda: 1: (\n    x\n):"
    _write_text(path, f"def f(x) -> lambda y: (\n    y\n):\n    pass\n\n{nested}\n    pass\n")

    semantics = analyze_source_file(tmp_path, path)

    assert [symbol.signature for symbol in semantics.symbols] == [
        "def f(x) -> lambda y: (\n    y\n):",
        nested,
    ]


def test_typescript_adapter_preserves_nested_test_target_paths(tmp_path: Path) -> None:
    """Removing __tests__ must keep nested subdirectories in inferred target paths."""
    from repobrain_engine.hub.language_adapters.typescript_adapter import (
        TypeScriptLanguageAdapter,
    )

    adapter = TypeScriptLanguageAdapter()
    cases = [
        ("src/__tests__/billing/cart.test.ts", "", ["src/billing/cart"]),
        ("src/__tests__/orders/cart.test.ts", "", ["src/orders/cart"]),
        ("src/__tests__/cart.test.ts", "", ["src/cart"]),
        ("src/billing/cart.test.ts", "", ["src/billing/cart"]),
        ("src/__Tests__/Orders/Cart.test.ts", "", ["src/Orders/Cart"]),
        ("src/__TESTS__/Orders/Cart.ts", "", ["src/Orders/Cart"]),
        (
            "src/__Tests__/Orders/Cart.spec.ts",
            'import { total } from "../../Orders/Cart";\nimport { helper } from "../../Shared/Money";\n',
            ["src/Orders/Cart", "src/Shared/Money"],
        ),
        (
            "src/__tests__/billing/cart.test.ts",
            'import { total } from "../../billing/cart";\nimport { helper } from "../../shared/money";\n',
            ["src/billing/cart", "src/shared/money"],
        ),
    ]
    for idx, (rel_path, content, expected) in enumerate(cases):
        workspace = tmp_path / f"case_{idx}"
        file_path = workspace / rel_path
        _write_text(file_path, content)
        record = adapter.analyze(workspace, file_path, rel_path, content)
        assert record.test_targets == expected, f"{rel_path}: {record.test_targets!r} != {expected!r}"


def test_go_adapter_indexes_grouped_type_declarations(tmp_path: Path) -> None:
    """Types inside ``type ( ... )`` are indexed, their fields and methods are not."""
    content = """package demo

type ( // grouped
\tUser struct {
\t\tID int
\t}
\tRepo interface {
\t\tGet(id int) User
\t}
\tID = int
)

type Plain struct{}
"""
    path = tmp_path / "demo.go"
    path.write_text(content, encoding="utf-8")

    semantics = GoLanguageAdapter().analyze(tmp_path, path, "demo.go", content)

    assert [(s.name, s.kind, s.line) for s in semantics.symbols] == [
        ("User", "struct", 4),
        ("Repo", "interface", 7),
        ("ID", "type", 10),
        ("Plain", "struct", 13),
    ]


@pytest.mark.parametrize(
    "block",
    [
        "type (User struct{ ID int; Age int }; Repo interface{ Get(); Put() })",
        "type (\n\tUser struct{}; Repo interface{}\n)",
        "type (User struct{}\n\tRepo interface{})",
        "type (User struct{}; /* a; b) */ Repo interface{};)",
    ],
)
def test_go_adapter_splits_grouped_types_on_semicolons(tmp_path: Path, block: str) -> None:
    """Grouped types sharing a line are all indexed, nested members are not."""
    content = f"package demo\n\n{block}\n\ntype Plain struct{{}}\n"
    path = tmp_path / "demo.go"
    path.write_text(content, encoding="utf-8")

    semantics = GoLanguageAdapter().analyze(tmp_path, path, "demo.go", content)

    assert [(s.name, s.kind) for s in semantics.symbols] == [
        ("User", "struct"),
        ("Repo", "interface"),
        ("Plain", "struct"),
    ]
