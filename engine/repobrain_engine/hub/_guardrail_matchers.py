"""Source analysis for guardrails. Parse each file once across applicable rules."""
from __future__ import annotations

import ast
import io
import re
import tokenize
from bisect import bisect_right
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cached_property
from pathlib import PurePosixPath

import regex as timed_regex

from ._universal_lexer import (
    CPP_SUFFIXES,
    JS_SUFFIXES,
    PYTHON_SUFFIXES,
    TS_SUFFIXES,
    mask_with_script_bounds,
    strip_comments_and_strings,
)

_NEWLINE = re.compile(r"\r\n?|\n")
_JS_NEWLINE = re.compile(r"\r\n?|[\n\u2028\u2029]")


def _import_aliases(node: ast.Import | ast.ImportFrom) -> Iterator[tuple[str, str]]:
    for item in node.names:
        if isinstance(node, ast.Import):
            name = item.name.split(".")[0]
            yield item.asname or name, item.name if item.asname else name
        elif item.name != "*":
            name = f"{node.module}.{item.name}" if node.module else item.name
            yield item.asname or item.name, name


def _module_imports(node: ast.AST) -> Iterator[ast.Import | ast.ImportFrom]:
    """Include module-level control flow, stopping at nested namespaces."""
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node
    elif not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.expr)):
        for child in ast.iter_child_nodes(node):
            yield from _module_imports(child)


class _Calls(ast.NodeVisitor):
    """Resolve imports and simple assignments in source order within each scope."""

    def __init__(self) -> None:
        self.aliases: dict[str, str] = {}
        self.module_aliases = self.enclosing = self.aliases
        self.module_imports: dict[str, tuple[int, str]] = {}
        self.calls: list[tuple[ast.Call, str]] = []
        self.class_patterns: list[ast.expr] = []

    def visit_Module(self, node: ast.Module) -> None:
        self.module_imports = {
            name: (stmt.lineno, target)
            for stmt in _module_imports(node)
            for name, target in _import_aliases(stmt)
        }
        self.generic_visit(node)

    @contextmanager
    def _scope(self, node: ast.AST) -> Iterator[None]:
        outer, enclosing = self.aliases, self.enclosing
        self.aliases = enclosing.copy()
        # Deferred bodies can see later module imports. Apply these once, before
        # function-local bindings can shadow them in this or any nested body.
        if enclosing is self.module_aliases and isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
        ):
            for name, (line, target) in self.module_imports.items():
                if line > node.lineno:
                    self.aliases[name] = target
        # Class attributes are visible in the class body but do not form a closure.
        if not isinstance(node, ast.ClassDef):
            self.enclosing = self.aliases
        try:
            yield
        finally:
            self.aliases, self.enclosing = outer, enclosing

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

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        self.aliases.update(_import_aliases(node))

    visit_ImportFrom = visit_Import

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.aliases.pop(node.id, None)

    def visit_match_case(self, node: ast.match_case) -> None:
        # Capture targets are strings, not Name(Store) nodes. Bind them
        # before the guard and keep sibling cases independent.
        shadowed = {}
        for pattern in ast.walk(node.pattern):
            if isinstance(pattern, ast.MatchClass):
                self.class_patterns.append(pattern.cls)
            if isinstance(pattern, (ast.MatchAs, ast.MatchStar)):
                name = pattern.name
            elif isinstance(pattern, ast.MatchMapping):
                name = pattern.rest
            else:
                continue
            if name and name in self.aliases:
                shadowed[name] = self.aliases.pop(name)
        self.generic_visit(node)
        if node.guard or not isinstance(node.pattern, ast.MatchAs) or node.pattern.pattern:
            self.aliases.update(shadowed)

    def visit_Assign(self, node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> None:
        if isinstance(node, ast.AnnAssign) and node.value is None:
            self.visit(node.annotation)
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

    def visit_ListComp(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        # Only the first iterable runs in the surrounding scope.
        self.visit(node.generators[0].iter)
        with self._scope(node):
            for index, generator in enumerate(node.generators):
                if index:
                    self.visit(generator.iter)
                self.visit(generator.target)
                for condition in generator.ifs:
                    self.visit(condition)
            if isinstance(node, ast.DictComp):
                self.visit(node.key)
                self.visit(node.value)
            else:
                self.visit(node.elt)

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef) -> None:
        # Defaults and decorators are evaluated in the enclosing scope.
        for field, value in ast.iter_fields(node):
            if field != "body":
                for child in value if isinstance(value, list) else [value]:
                    if isinstance(child, ast.AST):
                        self.visit(child)
        if not isinstance(node, ast.Lambda):
            self.aliases.pop(node.name, None)
        with self._scope(node):
            if not isinstance(node, ast.ClassDef):
                args = node.args
                for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                    if arg:
                        self.aliases.pop(arg.arg, None)
            for item in node.body if isinstance(node.body, list) else [node.body]:
                self.visit(item)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef


class _SourceText(str):
    """Keep offsets on the exact string passed to the string-based regex API.

    Raw text and masked code can have different line breaks. Neither the text
    nor its index should outlive the file being checked.
    """

    @cached_property
    def _offsets(self) -> dict[re.Pattern[str], list[int]]:
        return {}

    def line_starts(self, newline: re.Pattern[str]) -> list[int]:
        if newline not in self._offsets:
            self._offsets[newline] = _line_starts(self, newline)
        return self._offsets[newline]


class Source:
    def __init__(self, path: str, data: bytes | str):
        self.path = path
        self.suffix = PurePosixPath(path).suffix.lower()
        if isinstance(data, bytes):
            encoding = "utf-8"
            if self.suffix in PYTHON_SUFFIXES:
                encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
            data = data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        self.text = _SourceText(data)
        self.newline = _JS_NEWLINE if self.suffix in JS_SUFFIXES else _NEWLINE
        self.lines = self.newline.split(self.text)
        if self.lines[-1] == "":
            self.lines.pop()
        self._call_hits: dict[tuple[str, bool], list[dict]] = {}

    @cached_property
    def _python(self) -> _Calls:
        visitor = _Calls()
        visitor.visit(ast.parse(self.text, filename=self.path))
        return visitor

    @property
    def parsed_calls(self) -> list[tuple[ast.Call, str]]:
        return self._python.calls

    @cached_property
    def _calls_by_name(self) -> dict[str, list[tuple[ast.Call, str]]]:
        by_name: dict[str, list[tuple[ast.Call, str]]] = {}
        for call in self.parsed_calls:
            by_name.setdefault(call[1].rpartition(".")[2], []).append(call)
        return by_name

    @cached_property
    def calls(self) -> list[tuple[int, str]]:
        return [(node.lineno, name) for node, name in self.parsed_calls]

    def call_lines(self, forbidden: list[str]) -> set[int]:
        suffixes = tuple("." + name for name in forbidden)
        return {line for line, name in self.calls if name in forbidden or name.endswith(suffixes)}

    @cached_property
    def _masked(self) -> tuple[_SourceText, list[int]]:
        code, bounds = mask_with_script_bounds(self.text, self.path)
        return (self.text if code == self.text else _SourceText(code)), bounds

    @property
    def code(self) -> str:
        return self._masked[0]

    @cached_property
    def code_lines(self) -> list[str]:
        return self.newline.split(self.code)[:len(self.lines)]

    @cached_property
    def starts(self) -> list[int]:
        return self.text.line_starts(self.newline)

    def match_call_universal(self, symbol: str, *, allow_partial: bool = False) -> list[dict]:
        """Rules with overlapping scopes can forbid the same call in one file."""
        key = (symbol, allow_partial)
        if key not in self._call_hits:
            self._call_hits[key] = self._match_call(symbol, allow_partial)
        return [hit.copy() for hit in self._call_hits[key]]

    def _match_call(self, symbol: str, allow_partial: bool) -> list[dict]:
        parts = symbol.split(".")
        if not all(parts):
            raise ValueError("Expected a non-empty call symbol or dotted name")
        code, script_bounds = self._masked
        hits = {}
        patterns = set()
        if self.suffix in PYTHON_SUFFIXES:
            try:
                hits, patterns = _python_calls(self, symbol)
            except SyntaxError:
                if not allow_partial:
                    raise
                # Incomplete editors' buffers still get the universal scan.
                hits = {}
        # Only the lexical matcher requires a literal last component. Python
        # still needs to resolve aliases, normalized names and syntax errors.
        if parts[-1] not in code:
            return sorted(hits.values(), key=lambda hit: (hit["line"], hit["column"]))
        separator = r"\s*(?:\?\.|\.|::|->)\s*"
        if self.suffix == ".java":
            separator += r"(?:<[\w.$?,<>\[\]\s]+>\s*)?"
        name = separator.join(map(re.escape, parts))
        # A non-call candidate can overlap a call, e.g. api.api in api.api.api().
        callee = re.compile(rf"(?<![\w$])(?=({name})(?![\w$]))")
        for match in callee.finditer(code):
            end = match.end(1)
            if end in hits or end in patterns:
                continue
            # Between each script's start and end, JS rules treat void as an operator.
            ext = self.suffix
            if script_bounds and bisect_right(script_bounds, match.start()) % 2:
                ext = ".js"
            args = _call_args(code, match.start(), end, ext)
            if args is not None and not _is_declaration(code, match.start(), args, ext):
                hits[end] = _hit(self.starts, match.start(), "universal_lexer")
        return sorted(hits.values(), key=lambda hit: (hit["line"], hit["column"]))


def _line_starts(source: str, newline: re.Pattern[str]) -> list[int]:
    return [0, *(m.end() for m in newline.finditer(source))]


def _hit(starts: list[int], offset: int, backend: str) -> dict:
    line = bisect_right(starts, offset)
    return {"line": line, "column": offset - starts[line - 1] + 1, "actual_backend": backend}


def match_regex(
    source: str,
    path: str,
    pattern: str | re.Pattern[str] | timed_regex.Pattern,
    *,
    strip_trivia: bool = True,
    timeout: float = 0.05,
) -> list[dict]:
    """Return one-based match locations. Preserve the guardrail regex time limit."""
    code = strip_comments_and_strings(source, path) if strip_trivia else source
    if isinstance(pattern, re.Pattern):
        pattern = timed_regex.compile(pattern.pattern, pattern.flags)
    elif isinstance(pattern, str):
        pattern = timed_regex.compile(pattern, timed_regex.VERSION0 | timed_regex.MULTILINE)
    suffix = PurePosixPath(path).suffix.lower()
    newline = _JS_NEWLINE if suffix in JS_SUFFIXES else _NEWLINE
    starts = source.line_starts(newline) if isinstance(source, _SourceText) else _line_starts(source, newline)
    return [_hit(starts, match.start(), "regex") for match in pattern.finditer(code, timeout=timeout)]


_ANGLE_TYPES = TS_SUFFIXES | (CPP_SUFFIXES - {".c"}) | {".kt", ".kts", ".cs"}
_SPACE = re.compile(r"\s*")
_TYPE_TOKENS = re.compile(r"[^\w\s.,:$?*&]")


def _call_args(code: str, start: int, end: int, ext: str) -> int | None:
    """Return the position after the opening parenthesis of a direct call."""
    pos = _SPACE.match(code, end).end()
    if code.startswith(")", pos):
        # Only unwrap a grouped callee, never an argument in wrap(name)(x).
        prefix = code[max(0, start - 256):start].rstrip()
        if not prefix.endswith("("):
            return None
        owner = prefix[:-1].rstrip()
        if owner.endswith("?.") or (ext in _ANGLE_TYPES and owner.endswith(">") and not owner.endswith("=>")):
            return None
        if re.search(r"[\w$)\]]$", owner) and not re.search(r"\b(?:return|throw|await|yield|void)$", owner):
            return None
        pos = _SPACE.match(code, pos + 1).end()
    if ext in TS_SUFFIXES and code.startswith("!", pos):
        pos = _SPACE.match(code, pos + 1).end()
    if code.startswith("?.", pos):
        pos = _SPACE.match(code, pos + 2).end()
    if ext == ".rs" and code.startswith("::<", pos):
        pos += 2
    elif not ((ext in _ANGLE_TYPES and code.startswith("<", pos))
              or (ext == ".go" and code.startswith("[", pos))):
        return pos + 1 if code.startswith("(", pos) else None
    # Balance nested type arguments without crossing expression boundaries.
    if ext == ".go":
        item = _SPACE.match(code, pos + 1).end()
        if code[item:item + 1].isdigit():
            return None
    stack = []
    for token in _TYPE_TOKENS.finditer(code, pos):
        if token[0] in "<[":
            stack.append(">" if token[0] == "<" else "]")
        elif token[0] != stack.pop():
            return None
        elif not stack:
            pos = _SPACE.match(code, token.end()).end()
            return pos + 1 if code.startswith("(", pos) else None
    return None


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
_INTERFACE = re.compile(r"\binterface(?:\s+[\w$]+)?\s*\{[^{}]*\Z")
_RETURN_TYPE = re.compile(
    r"(?:^|[;{}])\s*(?:(?:public|private|protected|static|final|abstract|virtual|override|async|const)\s+)*"
    r"(?P<type>[\w$]+)(?:\.[\w$]+)*(?:<[\w.,?<> ]+>)?(?:\[\])?\s+\Z"
)
_EXPRESSION_KEYWORDS = {
    "return", "throw", "new", "await", "yield", "else", "do", "case", "delete", "co_return", "co_await",
}
_PARENS = re.compile(r"[()]")
_JS_MEMBER = re.compile(
    r"(?:^|[{},;])\s*(?:(?:static|async|get|set|public|private|protected|override)\s+)*(?:\*\s*)?#?\Z"
)
_JS_BODY = re.compile(r"\s*(?::[\w.$<>\[\]|\s]+)?\{")
_SIGNATURE_END = re.compile(r"\s*(?:[;{]|=>|throws\b)")
_METHOD_BODY = re.compile(r"[^(){};]*\)\s*(?::[\w.$<>\[\]|\s]+)?\{")
_CONTROL = re.compile(r"\b(?:if|while|for|switch|when|match|guard)\s+\Z")


def _after_params(code: str, args: int, suffix: re.Pattern[str]) -> bool:
    """Skip nested calls in defaults. Strings and comments are already masked."""
    depth = 1
    for token in _PARENS.finditer(code, args):
        depth += 1 if token[0] == "(" else -1
        if not depth:
            return bool(suffix.match(code, token.end()))
    return False


def _is_declaration(code: str, start: int, args: int, ext: str) -> bool:
    prefix = code[max(0, start - 256):start]
    if _DECLARATION.search(prefix):
        return True
    if ext in CPP_SUFFIXES:
        prefix = re.sub(r"(?:\b\w+\s*::\s*)+\Z", "", prefix)
    if prefix.rstrip().endswith((".", "->", "::")):
        return False
    if (ext == ".go" or ext in TS_SUFFIXES) and _INTERFACE.search(prefix):
        return True
    if ext in {".go", ".rs"}:
        # Functions have an explicit keyword. Conditions can end in any call.
        return False
    if ext in JS_SUFFIXES:
        return bool(_JS_MEMBER.search(prefix)) and _after_params(code, args, _JS_BODY)
    if _TYPED_DECLARATION.search(prefix):
        return True
    # Swift and Ruby use explicit declaration keywords. A call can take a block.
    if ext in {".swift", ".rb"}:
        return False
    if ext in CPP_SUFFIXES or ext in {".java", ".cs"}:
        result = _RETURN_TYPE.search(prefix)
        if result and result["type"] not in _EXPRESSION_KEYWORDS:
            return _after_params(code, args, _SIGNATURE_END)
    return bool(_METHOD_BODY.match(code, args) and not _CONTROL.search(prefix))


def _python_calls(source: Source, symbol: str) -> tuple[dict[int, dict], set[int]]:
    """Index semantic hits by the end of the callee, shared with lexical hits."""
    hits = {}
    # Python AST offsets count UTF-8 bytes, even when source is a str.
    def offset(line: int, column: int) -> int:
        if not source.lines[line - 1].isascii():
            column = len(source.lines[line - 1].encode()[:column].decode())
        return source.starts[line - 1] + column

    def end_offset(expr: ast.expr) -> int:
        assert expr.end_lineno is not None and expr.end_col_offset is not None
        return offset(expr.end_lineno, expr.end_col_offset)

    for node, name in source._calls_by_name.get(symbol.rpartition(".")[2], ()):
        if name != symbol and not name.endswith("." + symbol):
            continue
        func = node.func
        end = end_offset(func)
        # The AST sees expressions inside f-strings. Keep the same literal
        # boundary as the universal scan, including for aliased calls.
        if not source.code[end - 1].isspace():
            hits[end] = _hit(source.starts, offset(func.lineno, func.col_offset), "python_ast")
    return hits, {end_offset(cls) for cls in source._python.class_patterns}


def match_call_universal(source: str, path: str, symbol: str) -> list[dict]:
    """Find calls to a literal or dotted symbol, including simple Python aliases.

    Results use one-based lines and character columns. The lexical scan also
    covers partial files and split calls that Python parses as two statements.
    Source.call_lines remains strict for rules explicitly requiring a Python AST.
    """
    return Source(path, source).match_call_universal(symbol, allow_partial=True)
