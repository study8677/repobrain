"""Source analysis for guardrails. Parse each file once across applicable rules."""
from __future__ import annotations

import ast
import io
import re
import tokenize
from functools import cached_property
from pathlib import PurePosixPath

PYTHON_SUFFIXES = {".py", ".pyi", ".pyw"}
_SLASH_COMMENTS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".go"}

# Consume quoted text before looking for comment delimiters inside it.
_SLASH_TOKENS = re.compile(
    r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|(?P<comment>//[^\n]*|/\*.*?(?:\*/|\Z))""",
    re.DOTALL,
)


class _Calls(ast.NodeVisitor):
    """Resolve imports and simple assignments in source order within each scope."""

    def __init__(self) -> None:
        self.aliases: dict[str, str] = {}
        self.calls: list[tuple[int, str]] = []

    def _name(self, node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            owner = self._name(node.value)
            return f"{owner}.{node.attr}" if owner else node.attr
        return ""

    def visit_Call(self, node: ast.Call) -> None:
        if name := self._name(node.func):
            self.calls.append((node.lineno, name))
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
        return visitor.calls

    def call_lines(self, forbidden: list[str]) -> set[int]:
        suffixes = tuple("." + name for name in forbidden)
        return {line for line, name in self.calls if name in forbidden or name.endswith(suffixes)}

    @cached_property
    def code_lines(self) -> list[str]:
        if self.suffix in PYTHON_SUFFIXES:
            lines = self.lines.copy()
            for token in tokenize.generate_tokens(io.StringIO(self.text).readline):
                if token.type == tokenize.COMMENT:
                    row, column = token.start
                    lines[row - 1] = lines[row - 1][:column]
            return lines
        if self.suffix in _SLASH_COMMENTS:
            def strip(match: re.Match[str]) -> str:
                if match["comment"] is None:
                    return match[0]
                return " " + "\n" * match[0].count("\n")

            return _SLASH_TOKENS.sub(strip, self.text).split("\n")[:len(self.lines)]
        return self.lines
