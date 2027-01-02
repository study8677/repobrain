"""Regression coverage for generic Go types, functions and receivers."""

import json
import re
from pathlib import Path

import pytest
from repobrain_engine.hub import _semantic_cache, incremental
from repobrain_engine.hub.language_adapters import go_declarations
from repobrain_engine.hub.refresh_pipeline import refresh_pipeline
from repobrain_engine.hub.semantic_index import analyze_source_file
from repobrain_engine.hub.storage import knowledge_root


def test_go_adapter_extracts_generic_declarations(tmp_path: Path) -> None:
    """Type parameters must not hide functions or change type and receiver names."""
    path = tmp_path / "cache.go"
    path.write_text(
        (
            "package cache\n\n"
            "type Cache[K comparable, V any] struct {\n\titems map[K]V\n}\n\n"
            "type Set[S ~[]E, E comparable] interface {\n\tHas(E) bool\n}\n\n"
            "type Grid [3]struct {\n\tX int\n}\n\n"
            "type Table[\n\tK comparable, // key, not a slice []\n\tV []int,\n] struct {\n"
            "\trows map[K]V\n}\n\n"
            "type Items[T any] []T // holds [T] struct items\n\n"
            "type Index[K comparable] map[K] struct{}\n\n"
            "type Pair[K comparable /* ] */, V any] struct {}\n\n"
            "type Tree[\n\tK comparable, /* ]\n\t] */\n\tV any,\n] struct {\n}\n\n"
            "type Doc[T any] /* doc */ struct {}\n\n"
            "type Stack[T any]struct{}\n\n"
            "type (\n\tBox[T any] struct{}\n"
            "\tKeyed[K comparable /* ] */, V any]interface{}; Alias[T any] = Box[T]\n)\n\n"
            "type ( Inline[T any] struct{} )\n\n"
            "func Map[T, U any](in []T, f func(T) U) []U {\n\treturn nil\n}\n\n"
            "func (c *Cache[K, V]) Get(key K) V {\n\treturn c.items[key]\n}\n\n"
            "func (Cache[K, V]) Len() int {\n\treturn 0\n}\n"
        ),
        encoding="utf-8",
    )

    semantics = analyze_source_file(tmp_path, path)

    assert [(symbol.kind, symbol.qualified_name) for symbol in semantics.symbols] == [
        ("struct", "Cache"),
        ("interface", "Set"),
        ("type", "Grid"),
        ("struct", "Table"),
        ("type", "Items"),
        ("type", "Index"),
        ("struct", "Pair"),
        ("struct", "Tree"),
        ("struct", "Doc"),
        ("struct", "Stack"),
        ("struct", "Box"),
        ("interface", "Keyed"),
        ("type", "Alias"),
        ("struct", "Inline"),
        ("function", "Map"),
        ("method", "Cache.Get"),
        ("method", "Cache.Len"),
    ]
    assert [symbol.receiver for symbol in semantics.symbols if symbol.kind == "method"] == [
        "Cache", "Cache"
    ]
    assert "- func Map[T, U any](in []T, f func(T) U) []U {" in semantics.signature_summary


@pytest.mark.parametrize(
    ("brackets", "generic"),
    [
        ("[T any]", True),
        ("[K comparable, V any]", True),
        ("[T []int]", True),
        ("[T [3]int]", True),
        ("[T <-chan int]", True),
        ("[T ~int]", True),
        ("[T *C,]", True),
        ("[T *interface{ M() }]", True),
        ("[T interface{ M() }]", True),
        ("[]", False),
        ("[3]", False),
        ("[N]", False),
        ("[N * 2]", False),
        ("[N*C]", False),
        ("[N - 1]", False),
        ("[len(names)]", False),
        ("[max(N, 2)]", False),
        ("[pkg.N]", False),
    ],
)
@pytest.mark.parametrize("space", ["", " "])
def test_go_adapter_tells_type_parameters_from_array_lengths(
    tmp_path: Path, brackets: str, generic: bool, space: str
) -> None:
    """The contents of the brackets decide, not the space before them."""
    path = tmp_path / "grid.go"
    path.write_text(f"package grid\n\ntype Grid{space}{brackets}struct{{ X int }}\n", encoding="utf-8")

    semantics = analyze_source_file(tmp_path, path)

    assert [(symbol.kind, symbol.name) for symbol in semantics.symbols] == [
        ("struct" if generic else "type", "Grid")
    ]


def test_go_adapter_reads_a_tab_after_the_declaration_keyword(tmp_path: Path) -> None:
    """A tab after func or type must give the same symbols as a space."""
    spaced = (
        "package cache\n\n"
        "type Plain struct {\n\tID int\n}\n\n"
        "type Cache[K comparable, V any] struct {\n\titems map[K]V\n}\n\n"
        "func New() *Plain {\n\treturn nil\n}\n\n"
        "func Map[T any](in []T) []T {\n\treturn in\n}\n\n"
        "func (c *Cache[K, V]) Get(key K) V {\n\treturn c.items[key]\n}\n\n"
        "var functional, typeName = 1, 2\n\n"
        "/*\nfunc Hidden() {}\ntype Ghost struct{}\n*/\n"
        "// func Commented() {}\n"
    )
    tabbed = spaced.replace("func ", "func\t").replace("type ", "type\t")

    symbols = []
    for name, source in (("spaced.go", spaced), ("tabbed.go", tabbed)):
        path = tmp_path / name
        path.write_text(source, encoding="utf-8")
        symbols.append(analyze_source_file(tmp_path, path).symbols)

    def identity(symbol):
        return symbol.kind, symbol.qualified_name, symbol.receiver, symbol.line

    assert [identity(symbol) for symbol in symbols[1]] == [
        ("struct", "Plain", None, 3),
        ("struct", "Cache", None, 7),
        ("function", "New", None, 11),
        ("function", "Map", None, 15),
        ("method", "Cache.Get", "Cache", 19),
    ]
    assert [identity(symbol) for symbol in symbols[0]] == [
        identity(symbol) for symbol in symbols[1]
    ]
    assert symbols[1][2].signature == "func\tNew() *Plain {"


@pytest.mark.asyncio
async def test_old_generation_restores_tabbed_declarations_at_same_head(
    tmp_path: Path, monkeypatch, commit_workspace
) -> None:
    """The first refresh must rebuild an index from before the fix, and the next one do nothing."""
    (tmp_path / "cache.go").write_text(
        "package cache\n\nfunc\tNew() int {\n\treturn 1\n}\n", encoding="utf-8"
    )
    head = commit_workspace(tmp_path)
    monkeypatch.setenv("RB_REFRESH_SCAN_ONLY", "1")

    def symbols() -> set[str]:
        graph = json.loads(
            (knowledge_root(tmp_path) / "knowledge_graph.json").read_text(encoding="utf-8")
        )
        return {node["label"] for node in graph["nodes"] if node["id"].startswith("symbol:")}

    with monkeypatch.context() as old:
        cache_version = _semantic_cache.SEMANTIC_VERSION.partition(":")[2]
        old.setattr(_semantic_cache, "SEMANTIC_VERSION", f"4:{cache_version}")
        old.setattr(incremental, "GROUPING_VERSION", "functional-groups-v6")
        old.setattr(
            go_declarations, "_DECLARATION_START_RE", re.compile(r"\s*(?P<keyword>func|type) ")
        )
        await refresh_pipeline(tmp_path)
        assert "New" not in symbols()

    rebuilt = await refresh_pipeline(tmp_path)
    assert (rebuilt.overall_status, rebuilt.mode, rebuilt.head_sha) == ("success", "full", head)
    assert "New" in symbols()
    assert (await refresh_pipeline(tmp_path)).mode == "noop"
