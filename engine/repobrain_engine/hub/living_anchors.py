"""Python declaration identities for explicit living-knowledge symbol anchors.

A snapshot belongs to one read operation. Never reopen the working tree to
resolve an index anchor, or use a different read for the file and AST digests.
"""
from __future__ import annotations

import ast
import hashlib
import io
import re
import sys
import tokenize
from bisect import bisect_right
from codecs import BOM_UTF8
from collections import defaultdict
from functools import cached_property
from itertools import accumulate
from typing import Any

_VERSION = 1
_PARSER = f"python-ast-{sys.version_info.major}.{sys.version_info.minor}"
_DIRECTIVE = re.compile(r"#\s*(?:type:|noqa\b|nosec\b|pragma:|pyright:|mypy:|pylint:)", re.IGNORECASE)
_Declaration = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def validate_declaration(value: object, symbol: str) -> None:
    """Reject malformed metadata. Older parser versions require review on drift."""
    if not isinstance(value, dict) or value.get("language") != "python":
        raise ValueError("Invalid symbol anchor language.")
    name = value.get("qualified_name")
    if (not symbol or not isinstance(name, str) or not all(s.isidentifier() for s in name.split("."))
            or symbol not in (name, name.rsplit(".", 1)[-1])
            or value.get("kind") not in ("FunctionDef", "AsyncFunctionDef", "ClassDef")
            or type(value.get("version")) is not int or not isinstance(value.get("parser"), str)
            or not isinstance(value.get("digest"), str)
            or not re.fullmatch("[0-9a-f]{64}", value["digest"])):
        raise ValueError("Invalid symbol anchor identity or digest.")
    for key in ("start_byte", "end_byte"):
        if type(value.get(key)) is not int or value[key] < 0:
            raise ValueError("Invalid symbol anchor byte range.")
    if value["end_byte"] <= value["start_byte"]:
        raise ValueError("Invalid symbol anchor byte range.")
    if "start_column" in value or "end_column" in value:
        for key in ("start_column", "end_column"):
            if type(value.get(key)) is not int or value[key] < 0:
                raise ValueError("Invalid symbol anchor byte column.")


class _Declarations(ast.NodeVisitor):
    def __init__(self, data: bytes, offsets: list[int]):
        self.owner = ""
        self.nodes: dict[str, list[_Declaration]] = defaultdict(list)
        self.imports: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        self.directives: list[tuple[int, str]] = []
        self.identifiers: dict[str, set[int]] = defaultdict(set)
        self.offsets = offsets
        self.data = data
        self.decorators: list[int] = []
        self.visit(ast.parse(data, type_comments=True))
        for token in tokenize.tokenize(io.BytesIO(data).readline):
            if token.type == tokenize.ENCODING:
                self.encoding = token.string
            elif token.string == "@" and not token.line[:token.start[1]].strip():
                self.decorators.append(token.start[0])
            elif token.type == tokenize.NAME:
                self.identifiers[token.string].add(token.start[0])
            elif token.type == tokenize.COMMENT and _DIRECTIVE.match(token.string):
                self.directives.append((token.start[0], token.string.strip()))

    def byte_column(self, line: int, column: int) -> int:
        # AST columns count UTF-8 bytes after decoding the source signature
        # and coding cookie. The public byte span slices the original bytes.
        if self.encoding == "utf-8":
            return column + (len(BOM_UTF8) if line == 1 and self.data.startswith(BOM_UTF8) else 0)
        raw = self.data[self.offsets[line - 1]:self.offsets[line]]
        prefix = raw.decode(self.encoding).encode("utf-8")[:column].decode("utf-8")
        return len(prefix.encode(self.encoding))

    def visit_FunctionDef(self, node: _Declaration) -> None:
        parent = self.owner
        self.owner = f"{parent}.{node.name}" if parent else node.name
        self.nodes[self.owner].append(node)
        self.generic_visit(node)
        self.owner = parent

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports[self.owner].append((alias.asname or alias.name.split(".")[0], "", alias.name))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = "." * node.level + (node.module or "")
        for alias in node.names:
            self.imports[self.owner].append((alias.asname or alias.name, module, alias.name))

    def describe(self, name: str, node: _Declaration) -> dict[str, Any]:
        # ast.dump omits source locations, but preserves decorators, annotations,
        # defaults, literal values and statement order. Include external imports
        # used by this declaration, never the bodies of unrelated declarations.
        used = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        owners = name.split(".")[:-1]
        bindings = [
            (depth, binding)
            for depth in range(len(owners) + 1)
            for binding in self.imports.get(".".join(owners[:depth]), ())
            if binding[0] in used or binding[0] == "*" or binding[1] == "__future__"
        ]
        start = node.lineno
        if node.decorator_list:
            # For @(\n expr\n) the AST points at expr, not the leading @.
            start = self.decorators[bisect_right(self.decorators, node.decorator_list[0].lineno) - 1]
        end = node.end_lineno
        start_column = self.byte_column(start, node.col_offset)
        end_column = self.byte_column(end, node.end_col_offset)
        directives = [text for line, text in self.directives if start <= line <= end]
        # Independent imports can move freely. Preserve order for rebindings
        # of the same alias, where the final assignment changes its meaning.
        bindings.sort(key=lambda entry: (entry[0], entry[1][0]))
        canonical = repr((ast.dump(node), bindings, directives))
        return {
            "line": start, "end_line": end,
            "declaration": {
                "language": "python", "version": _VERSION, "parser": _PARSER,
                "qualified_name": name, "kind": type(node).__name__,
                "start_column": start_column, "end_column": end_column,
                "start_byte": self.offsets[start - 1] + start_column,
                "end_byte": self.offsets[end - 1] + end_column,
                "digest": hashlib.sha256(canonical.encode()).hexdigest(),
            },
        }


class AnchorSource:
    def __init__(self, data: bytes):
        self.data = data
        self.sha256 = hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()
        self._spans: dict[str, dict[str, Any]] = {}

    @cached_property
    def offsets(self) -> list[int]:
        return list(accumulate(map(len, self.data.splitlines(keepends=True)), initial=0))

    def locate_unchanged(self, anchor: dict[str, Any]) -> None:
        """A normalized hash hit can still represent a different CRLF checkout."""
        span = anchor["declaration"]
        if "start_column" not in span:
            return
        start, end = anchor["line"], anchor["end_line"]
        if end >= len(self.offsets):
            raise ValueError("Invalid symbol anchor line range.")
        anchor["declaration"] = {
            **span,
            "start_byte": self.offsets[start - 1] + span["start_column"],
            "end_byte": self.offsets[end - 1] + span["end_column"],
        }

    @cached_property
    def declarations(self) -> _Declarations | None:
        try:
            return _Declarations(self.data, self.offsets)
        except (SyntaxError, UnicodeError, tokenize.TokenError, RecursionError):
            # Existing non-declaration symbol hints use whole-file validation.
            # A previously resolved declaration must fail closed on parse errors.
            return None

    def resolve(
        self, symbol: str, line: int | None, end_line: int | None,
        previous: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Bind once by name/range, then only by exact qualified identity."""
        declarations = self.declarations
        if declarations is None:
            if previous:
                raise ValueError("Python source no longer parses")
            return None
        if previous:
            name = previous["qualified_name"]
        else:
            names = [
                name for name, nodes in declarations.nodes.items()
                if symbol in (name, name.rsplit(".", 1)[-1])
                and any(line is None or line <= node.lineno <= (end_line or line) for node in nodes)
            ]
            if not names:
                # Imports and call-site hints are still valid file anchors.
                # A substring in a comment or a longer name is not a symbol.
                occurrences = declarations.identifiers.get(symbol.rsplit(".", 1)[-1], ())
                if not any(line is None or line <= n <= (end_line or line) for n in occurrences):
                    raise ValueError(f"Anchor symbol {symbol!r} not found in Python source range.")
                return None
            if len(names) != 1:
                raise ValueError(f"Ambiguous Python symbol {symbol!r}")
            name = names[0]
        nodes = declarations.nodes.get(name, [])
        if not nodes:
            raise ValueError("Python symbol deleted or renamed")
        # A repeated enclosing class/function can shadow the sole declaration
        # of a method just as a duplicate method in the same class can.
        parts = name.split(".")
        if any(len(declarations.nodes[".".join(parts[:i])]) != 1 for i in range(1, len(parts) + 1)):
            raise ValueError(f"Ambiguous Python symbol {name!r}")
        if previous and previous["kind"] != type(nodes[0]).__name__:
            raise ValueError("Python symbol kind changed")
        if name not in self._spans:
            self._spans[name] = declarations.describe(name, nodes[0])
        return self._spans[name]

    def check_symbol(self, anchor: dict[str, Any]) -> str | None:
        """Relocate a verified view in memory only. Return a reason on drift."""
        previous = anchor["declaration"]
        if previous["version"] != _VERSION or previous["parser"] != _PARSER:
            return "Python parser or normalization version changed"
        try:
            current = self.resolve(anchor["symbol"], None, None, previous)
        except (ValueError, RecursionError) as exc:
            return str(exc)
        if current["declaration"]["digest"] != previous["digest"]:
            return "Python declaration or import binding changed"
        anchor.update(current, declaration=dict(current["declaration"]), sha256=self.sha256)
        return None
