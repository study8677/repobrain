"""Collect Go declaration signatures and distinguish type parameters from array lengths."""

from __future__ import annotations

import re
from collections.abc import Iterator

_TYPE_BLOCK_START_RE = re.compile(r"^\s*type\s*\(")
# Go accepts a space or a tab after the keyword.
_DECLARATION_START_RE = re.compile(r"\s*(?P<keyword>func|type)[ \t]")
# The start of a type parameter without a comma: a name followed by a type, as in
# "T any", "T []int", "T <-chan int" or "T *interface{}". An array length is an
# expression instead: "3", "N", "N * 2", "len(x)". Like Go, read "T *C" as a product.
_TYPE_PARAMETER_RE = re.compile(
    r"\s*\w+(?:\s+\w|\s*\[[^\]]*\]\s*[\w*(\[]|\s*\[\s*\]|\s*<-|\s*\*\s*interface\b)"
)

# Comments and literals, whose brackets do not count, or one bracket.
_GO_TOKEN_RE = re.compile(
    r"""//[^\n]*|/\*.*?(?:\*/|\Z)|`[^`]*(?:`|\Z)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|[()\[\]{}]""",
    re.DOTALL,
)


def iter_declarations(content: str) -> Iterator[tuple[int, str]]:
    """Yield the line index and text of each top-level func and type declaration."""
    lines = content.splitlines()
    code_lines = _blank_comments_and_literals(content).splitlines()
    top_level = _top_level_lines(content)
    for index, line in enumerate(lines):
        if index not in top_level:
            continue
        if _TYPE_BLOCK_START_RE.match(code_lines[index]):
            yield from _grouped_types(lines, code_lines, index)
        elif _DECLARATION_START_RE.match(line):
            yield index, _collect_declaration(lines, code_lines, index)


def is_func(declaration: str) -> bool:
    """Tell a function or method declaration from a type declaration."""
    match = _DECLARATION_START_RE.match(declaration)
    return match is not None and match["keyword"] == "func"


def _grouped_types(
    lines: list[str], code_lines: list[str], block_index: int
) -> Iterator[tuple[int, str]]:
    """Yield the declarations of a ``type ( ... )`` block, each prefixed with ``type``.

    A declaration ends at a newline or ``;`` outside every bracket, so several
    can share a line, including the lines that open and close the block.
    """
    text = "\n".join(lines[block_index:])
    code = "\n".join(code_lines[block_index:])  # Same offsets as text.
    start = code.index("(") + 1
    depth = 0
    for position in range(start, len(code)):
        char = code[position]
        if char in "([{":
            depth += 1
            continue
        if char in ")]}" and depth:
            depth -= 1
            continue
        if depth or char not in ";\n)":
            continue

        segment_code = code[start:position]
        if segment_code.strip():
            first = start + len(segment_code) - len(segment_code.lstrip())
            declaration = _collect_declaration(
                text[first:position].splitlines(),
                code[first:position].splitlines(),
                0,
            )
            line_index = block_index + code.count("\n", 0, first)
            yield line_index, f"type {declaration.strip()}"
        if char == ")":
            return  # The end of the block.
        start = position + 1


def _top_level_lines(content: str) -> set[int]:
    """Return the indexes of the lines that start outside every bracket, string and comment."""
    starts: dict[int, int] = {}
    position = 0
    for index, line in enumerate(content.splitlines(keepends=True)):
        starts[position] = index
        position += len(line)
    top_level = set(starts.values())
    depth = 0
    nested_from = 0
    for match in _GO_TOKEN_RE.finditer(content):
        token = match.group()
        if token in ("(", "[", "{"):
            if depth == 0:
                nested_from = match.end()
            depth += 1
            continue
        if token in (")", "]", "}"):
            depth = max(0, depth - 1)
            if depth:
                continue
            span = range(nested_from, match.end())
        elif depth == 0:
            span = range(match.start() + 1, match.end())
        else:
            continue
        top_level.difference_update(starts[at] for at in span if at in starts)
    if depth:
        top_level.difference_update(
            starts[at] for at in range(nested_from, len(content)) if at in starts
        )
    return top_level


def _blank_comments_and_literals(content: str) -> str:
    """Replace comments and literals with spaces, so that every line keeps its place."""
    return _GO_TOKEN_RE.sub(
        lambda match: match.group()
        if match.group() in "()[]{}"
        else re.sub(r"\S", " ", match.group()),
        content,
    )


def _collect_declaration(
    lines: list[str], code_lines: list[str], start_index: int
) -> str:
    """Collect a Go declaration up to its opening body brace or its last line."""
    collected: list[str] = []
    # Parameters, results and type parameters can each span several lines.
    open_groups = 0
    for index in range(start_index, len(lines)):
        collected.append(lines[index].rstrip())
        for char in code_lines[index]:
            if char in "([":
                open_groups += 1
            elif char in ")]":
                open_groups -= 1
            elif char == "{" and open_groups <= 0:
                break  # The body: its brackets are not part of the signature.
        if open_groups <= 0:
            break
    return "\n".join(collected)


def type_header(declaration: str) -> str:
    """Return a type declaration without its comments and type parameters."""
    header = " ".join(_blank_comments_and_literals(declaration).split())

    start = header.find("[")
    if start < 0 or not re.fullmatch(r"type\s+\w+\s*", header[:start]):
        return header
    depth = 0
    has_comma = False
    for end in range(start, len(header)):
        char = header[end]
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        elif char == "," and depth == 1:
            has_comma = True
        if depth == 0:
            inner = header[start + 1 : end]
            if has_comma or "~" in inner or _TYPE_PARAMETER_RE.match(inner):
                return f"{header[:start].rstrip()} {header[end + 1 :].lstrip()}"
            return header  # An array or slice type.
    return header
