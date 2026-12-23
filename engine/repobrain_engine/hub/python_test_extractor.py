"""Static Python test index extraction.

The extractor reads test source with :mod:`ast` only. It never executes tests,
imports the module under inspection, or calls a model. Each entry records what a
test is about, never whether it passed.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class PythonTestEntry:
    """One row of the test index."""

    path: str
    test: str | None
    scenario: str | None


def extract_python_tests(source: str, path: str) -> list[PythonTestEntry]:
    """Extract test index entries from Python source without executing it.

    ``path`` is preserved verbatim in every returned entry. When no test can be
    identified statically (a helper-only file, dynamically generated tests, or a
    source that fails to parse), a single entry with ``test`` and ``scenario``
    set to ``None`` keeps the file path in the index.

    Test functions and methods are indexed by their qualified name. Parameterized
    tests are indexed once under their base name; parameter variants are not
    guessed or executed. A scenario comes from the first non-empty docstring
    line, otherwise from a readable form of the test name. Opaque names (for
    example ``test_1`` or ``test_x``) get no scenario instead of a guess.
    """
    try:
        module = ast.parse(source)
    except (SyntaxError, ValueError):
        return [_unidentified(path)]

    entries: list[PythonTestEntry] = []
    for node in module.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test"):
                entries.append(_entry(node, path, node.name))
        elif isinstance(node, ast.ClassDef) and _is_test_class(node):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test"):
                    entries.append(_entry(child, path, f"{node.name}.{child.name}"))

    return entries or [_unidentified(path)]


def extract_python_tests_from_file(file_path: str | Path, *, path: str | None = None) -> list[PythonTestEntry]:
    """Extract test entries from a UTF-8 Python file.

    ``path`` is the value to record in each entry and defaults to the POSIX form
    of ``file_path``. An unreadable file yields the same path-only entry as a
    source that cannot be parsed.
    """
    file_path = Path(file_path)
    display_path = path if path is not None else file_path.as_posix()
    try:
        source = file_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return [_unidentified(display_path)]
    return extract_python_tests(source, display_path)


def _is_test_class(node: ast.ClassDef) -> bool:
    if node.name.startswith("Test"):
        return True
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id.endswith("TestCase"):
            return True
        if isinstance(base, ast.Attribute) and base.attr.endswith("TestCase"):
            return True
    return False


def _entry(node: ast.FunctionDef | ast.AsyncFunctionDef, path: str, test: str) -> PythonTestEntry:
    return PythonTestEntry(path=path, test=test, scenario=_scenario(node))


def _scenario(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    docstring = ast.get_docstring(node, clean=True)
    if docstring:
        for line in docstring.splitlines():
            line = _WHITESPACE.sub(" ", line).strip()
            if line:
                return line
    return _readable_name(node.name)


def _readable_name(name: str) -> str | None:
    if name.startswith("test_"):
        remainder = name[len("test_") :]
    elif name == "test":
        return None
    else:
        remainder = name

    parts = [part for part in remainder.split("_") if part]
    if not any(len(part) >= 2 and any(char.isalpha() for char in part) for part in parts):
        return None
    phrase = " ".join(parts)
    return phrase[0].upper() + phrase[1:]


def _unidentified(path: str) -> PythonTestEntry:
    return PythonTestEntry(path=path, test=None, scenario=None)
