"""Tests for hub.python_test_extractor."""

from pathlib import Path

import pytest
from repobrain_engine.hub.python_test_extractor import (
    PythonTestEntry,
    extract_python_tests,
    extract_python_tests_from_file,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "python_test_index"


def test_extracts_module_functions_and_class_methods() -> None:
    entries = extract_python_tests_from_file(FIXTURE_DIR / "sample_tests.py", path="tests/test_cart.py")

    assert entries == [
        PythonTestEntry("tests/test_cart.py", "test_module_function_with_docstring", "Checks module-level extraction."),
        PythonTestEntry("tests/test_cart.py", "test_async_module_function", "Async module function"),
        PythonTestEntry("tests/test_cart.py", "test_parameterized_module_function", "Covers parameterized tests."),
        PythonTestEntry("tests/test_cart.py", "test_1", None),
        PythonTestEntry("tests/test_cart.py", "test_x", None),
        PythonTestEntry("tests/test_cart.py", "test_rejects_duplicate_request", "Rejects duplicate request"),
        PythonTestEntry("tests/test_cart.py", "TestCart.test_retry_keeps_one_item", "Retrying the same request keeps a single cart item."),
        PythonTestEntry("tests/test_cart.py", "TestCart.test_async_checkout", "Async checkout"),
        PythonTestEntry("tests/test_cart.py", "TestCart.test_add_item", "Add item"),
    ]


def test_helper_only_file_preserves_path() -> None:
    entries = extract_python_tests_from_file(FIXTURE_DIR / "helpers_only.py", path="tests/test_helpers.py")

    assert entries == [PythonTestEntry("tests/test_helpers.py", None, None)]


def test_path_is_preserved_verbatim() -> None:
    entries = extract_python_tests("def test_ok():\n    pass\n", "engine/tests/test_ok.py")

    assert entries == [PythonTestEntry("engine/tests/test_ok.py", "test_ok", "Ok")]


def test_unittest_testcase_class_is_recognized() -> None:
    source = (
        "import unittest\n"
        "\n"
        "class CartTests(unittest.TestCase):\n"
        "    def test_total(self):\n"
        "        \"\"\"Computes the cart total.\"\"\"\n"
        "        pass\n"
    )

    entries = extract_python_tests(source, "tests/test_cart_total.py")

    assert entries == [PythonTestEntry("tests/test_cart_total.py", "CartTests.test_total", "Computes the cart total.")]


def test_multiline_docstring_uses_first_non_empty_line() -> None:
    source = "def test_shipping():\n    \"\"\"\n    Computes shipping tax.\n\n    Extra details are ignored.\n    \"\"\"\n    pass\n"

    entries = extract_python_tests(source, "tests/test_shipping.py")

    assert entries == [PythonTestEntry("tests/test_shipping.py", "test_shipping", "Computes shipping tax.")]


def test_unparseable_source_preserves_path() -> None:
    entries = extract_python_tests("def test_broken(:\n", "tests/test_broken.py")

    assert entries == [PythonTestEntry("tests/test_broken.py", None, None)]


def test_unreadable_file_preserves_path(tmp_path: Path) -> None:
    entries = extract_python_tests_from_file(tmp_path / "missing.py", path="tests/test_missing.py")

    assert entries == [PythonTestEntry("tests/test_missing.py", None, None)]


def test_utf8_bom_preserves_test_metadata(tmp_path: Path) -> None:
    source = 'def test_cart():\n    """Cart empty."""\n    pass\n'
    plain = tmp_path / "test_plain.py"
    with_bom = tmp_path / "test_bom.py"
    plain.write_bytes(source.encode("utf-8"))
    with_bom.write_bytes(b"\xef\xbb\xbf" + source.encode("utf-8"))

    expected = [PythonTestEntry("tests/test_cart.py", "test_cart", "Cart empty.")]
    assert extract_python_tests_from_file(plain, path="tests/test_cart.py") == expected
    assert extract_python_tests_from_file(with_bom, path="tests/test_cart.py") == expected


@pytest.mark.parametrize("prefix", [b"", b"#!/usr/bin/env python3\n"], ids=["first-line", "after-shebang"])
def test_source_encoding_declaration_preserves_scenario(tmp_path: Path, prefix: bytes) -> None:
    source = tmp_path / "test_menu.py"
    source.write_bytes(prefix + b'# coding: latin-1\ndef test_menu():\n    """Caf\xe9 menu."""\n')

    assert extract_python_tests_from_file(source, path="test_menu.py") == [
        PythonTestEntry("test_menu.py", "test_menu", "Café menu.")
    ]


@pytest.mark.parametrize(
    "data",
    [
        b"# coding: no-such-encoding\ndef test_menu(): pass\n",
        b"\xef\xbb\xbf# coding: latin-1\ndef test_menu(): pass\n",
        b'# coding: ascii\ndef test_menu():\n    """Caf\xe9 menu."""\n',
    ],
    ids=["unknown", "conflicting-bom", "invalid-ascii"],
)
def test_invalid_source_encoding_preserves_path(tmp_path: Path, data: bytes) -> None:
    source = tmp_path / "test_menu.py"
    source.write_bytes(data)

    assert extract_python_tests_from_file(source, path="test_menu.py") == [PythonTestEntry("test_menu.py", None, None)]


def test_invalid_utf8_preserves_path(tmp_path: Path) -> None:
    malformed = tmp_path / "test_bad_encoding.py"
    malformed.write_bytes(b"\xff\xfe\x00def test_cart():\n    pass\n")

    entries = extract_python_tests_from_file(malformed, path="tests/test_bad_encoding.py")

    assert entries == [PythonTestEntry("tests/test_bad_encoding.py", None, None)]
