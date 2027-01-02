"""Regression coverage for generic Go types, functions and receivers."""

from pathlib import Path

import pytest
from repobrain_engine.hub.semantic_index import analyze_source_file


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
