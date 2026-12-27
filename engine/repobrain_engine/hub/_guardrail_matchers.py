"""Source analysis for guardrails. Parse each file once across applicable rules."""
from __future__ import annotations

import ast
import io
import re
import tokenize
from bisect import bisect_right
from functools import cached_property
from pathlib import PurePosixPath

import regex as timed_regex

from ._universal_lexer import PYTHON_SUFFIXES, strip_comments_and_strings

_NEWLINE = re.compile(r"\r\n?|\n")


class _Calls(ast.NodeVisitor):
    """Resolve imports and simple assignments in source order within each scope."""

    def __init__(self) -> None:
        self.aliases: dict[str, str] = {}
        self.calls: list[tuple[ast.Call, str]] = []

    def _name(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            owner = self._name(node.value)
            return f"{owner}.{node.attr}" if owner else node.attr
        return ""

    def visit_Call(self, node: ast.Call) -> None:
        if name := self._name(node.func):
            self.calls.append((node, name))
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for item in node.names:
            name = item.name.split(".")[0]
            self.aliases[item.asname or name] = item.name if item.asname else name

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for item in node.names:
            if item.name != "*":
                name = f"{node.module}.{item.name}" if node.module else item.name
                self.aliases[item.asname or item.name] = name

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.aliases.pop(node.id, None)

    def visit_Assign(self, node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> None:
        if node.value is None:
            return
        self.visit(node.value)
        name = self._name(node.value)
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            self.visit(target)
            if name and isinstance(target, ast.Name):
                self.aliases[target.id] = name
        if isinstance(node, ast.AnnAssign):
            self.visit(node.annotation)

    visit_AnnAssign = visit_Assign
    visit_NamedExpr = visit_Assign

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef) -> None:
        # Defaults and decorators are evaluated in the enclosing scope.
        for field, value in ast.iter_fields(node):
            if field != "body":
                for child in value if isinstance(value, list) else [value]:
                    if isinstance(child, ast.AST):
                        self.visit(child)
        if not isinstance(node, ast.Lambda):
            self.aliases.pop(node.name, None)
        outer = self.aliases
        self.aliases = outer.copy()
        if not isinstance(node, ast.ClassDef):
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg:
                    self.aliases.pop(arg.arg, None)
        for item in node.body if isinstance(node.body, list) else [node.body]:
            self.visit(item)
        self.aliases = outer

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef


class Source:
    def __init__(self, path: str, data: bytes):
        self.path = path
        self.suffix = PurePosixPath(path).suffix.lower()
        encoding = "utf-8"
        if self.suffix in PYTHON_SUFFIXES:
            encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
        self.text = data.decode(encoding, errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        self.lines = self.text.split("\n")
        if self.lines[-1] == "":
            self.lines.pop()

    @cached_property
    def calls(self) -> list[tuple[int, str]]:
        visitor = _Calls()
        visitor.visit(ast.parse(self.text, filename=self.path))
        return [(node.lineno, name) for node, name in visitor.calls]

    def call_lines(self, forbidden: list[str]) -> set[int]:
        suffixes = tuple("." + name for name in forbidden)
        return {line for line, name in self.calls if name in forbidden or name.endswith(suffixes)}

    @cached_property
    def code_lines(self) -> list[str]:
        code = strip_comments_and_strings(self.text, self.path)
        return code.split("\n")[:len(self.lines)]


def _line_starts(source: str) -> list[int]:
    return [0, *(m.end() for m in _NEWLINE.finditer(source))]


def _hit(starts: list[int], offset: int, backend: str) -> dict:
    line = bisect_right(starts, offset)
    return {"line": line, "column": offset - starts[line - 1] + 1, "actual_backend": backend}


def match_regex(
    source: str,
    path: str,
    pattern: str | re.Pattern[str] | timed_regex.Pattern,
    *,
    strip_trivia: bool = True,
) -> list[dict]:
    """Return one-based match locations. Preserve the guardrail regex time limit."""
    code = strip_comments_and_strings(source, path) if strip_trivia else source
    if isinstance(pattern, re.Pattern):
        pattern = timed_regex.compile(pattern.pattern, pattern.flags)
    elif isinstance(pattern, str):
        pattern = timed_regex.compile(pattern, timed_regex.VERSION0 | timed_regex.MULTILINE)
    starts = _line_starts(source)
    return [_hit(starts, match.start(), "regex") for match in pattern.finditer(code, timeout=0.05)]


# Match a declaration immediately before the name, including Go receivers,
# generator functions, and qualified Ruby methods. A bounded window keeps
# checking many calls on one line inexpensive.
_DECLARATION = re.compile(
    r"\b(?:(?:def|fn|fun|sub|class|struct|interface|procedure|macro|defp|defmacro)\s+"
    r"|function\b\s*(?:[*&]\s*)?|func\s+(?:\([^()]*\)\s*)?)"
    r"(?:[\w$]+\s*(?:\.|::)\s*)*\Z",
    re.IGNORECASE,
)
_TYPED_DECLARATION = re.compile(
    r"\b(?:void|bool|boolean|byte|short|int|long|float|double|decimal|char|string|auto|"
    r"unsigned|signed|static|public|private|protected|abstract|extern|virtual)[ \t]+[*&]*[ \t]*\Z"
)
# A method can have no keyword or return type, as in a JS class or object.
_METHOD_BODY = re.compile(r"[^(){};]*\)\s*(?::[\w.$<>\[\]|\s]+)?\{")
_CONTROL = re.compile(r"\b(?:if|while|for|switch|when|match|guard)\s+\Z")


def _is_declaration(code: str, start: int, args: int) -> bool:
    prefix = code[max(0, start - 256):start]
    if _DECLARATION.search(prefix):
        return True
    if prefix.rstrip().endswith((".", "->", "::")):
        return False
    if _TYPED_DECLARATION.search(prefix):
        return True
    return bool(_METHOD_BODY.match(code, args) and not _CONTROL.search(prefix))


def _python_calls(source: str, path: str, symbol: str, starts: list[int], code: str) -> dict[int, dict]:
    """Index semantic hits by the end of the callee, shared with lexical hits."""
    visitor = _Calls()
    visitor.visit(ast.parse(source, filename=path))
    hits = {}
    # Python AST offsets count UTF-8 bytes, even when source is a str.
    lines = None if source.isascii() else _NEWLINE.split(source)

    def offset(line: int, column: int) -> int:
        if lines is not None and not lines[line - 1].isascii():
            column = len(lines[line - 1].encode()[:column].decode())
        return starts[line - 1] + column

    for node, name in visitor.calls:
        if name != symbol and not name.endswith("." + symbol):
            continue
        func = node.func
        assert func.end_lineno is not None and func.end_col_offset is not None
        end = offset(func.end_lineno, func.end_col_offset)
        # The AST sees expressions inside f-strings. Keep the same literal
        # boundary as the universal scan, including for aliased calls.
        if not code[end - 1].isspace():
            hits[end] = _hit(starts, offset(func.lineno, func.col_offset), "python_ast")
    return hits


def match_call_universal(source: str, path: str, symbol: str) -> list[dict]:
    """Find calls to a literal or dotted symbol, including simple Python aliases.

    Results use one-based lines and character columns. The lexical scan also
    covers partial files and split calls that Python parses as two statements.
    Source.call_lines remains strict for rules explicitly requiring a Python AST.
    """
    parts = symbol.split(".")
    if not all(parts):
        raise ValueError("Expected a non-empty call symbol or dotted name")
    name = r"\s*(?:\?\.|\.|::|->)\s*".join(map(re.escape, parts))
    call = re.compile(rf"(?<![\w$])({name})\s*(?:\?\.\s*)?\(")
    starts = _line_starts(source)
    code = strip_comments_and_strings(source, path)
    hits = {}
    if PurePosixPath(path).suffix.lower() in PYTHON_SUFFIXES:
        try:
            hits = _python_calls(source, path, symbol, starts, code)
        except SyntaxError:
            # Incomplete editors' buffers still get the universal scan.
            hits = {}
    for match in call.finditer(code):
        if match.end(1) not in hits and not _is_declaration(code, match.start(), match.end()):
            hits[match.end(1)] = _hit(starts, match.start(), "universal_lexer")
    return sorted(hits.values(), key=lambda hit: (hit["line"], hit["column"]))
