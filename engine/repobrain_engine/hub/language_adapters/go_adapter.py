"""Go semantic adapter for hub knowledge graph and grouping."""
from __future__ import annotations

import re
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

from repobrain_engine.hub.language_adapters.base import FileSemantics, SymbolDef


_PACKAGE_RE = re.compile(
    r"^\s*package\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?://[^\n]*)?$",
    re.MULTILINE,
)
_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:[A-Za-z_][A-Za-z0-9_]*\s+)?(?:"([^"]+)")', re.MULTILINE)
_IMPORT_BLOCK_START_RE = re.compile(r"^\s*import\s*\(\s*(?://.*)?$")
_IMPORT_BLOCK_END_RE = re.compile(r"^\s*\)\s*(?://.*)?$")
_FUNC_RE = re.compile(
    r"^func\s*(?:\((?P<receiver>[^)]+)\)\s*)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*[\[(]",
)
_TYPE_RE = re.compile(
    r"^type\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s+(?P<kind>struct|interface)\b",
)
_TYPE_FALLBACK_RE = re.compile(r"^type\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\b")
_TYPE_BLOCK_START_RE = re.compile(r"^\s*type\s*\(")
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


class GoLanguageAdapter:
    """Analyze Go files with a lightweight repo-friendly parser."""

    name = "go"
    supported_suffixes: frozenset[str] = frozenset({".go"})

    def analyze(
        self,
        workspace: Path,
        abs_path: Path,
        rel_path: str,
        content: str,
    ) -> FileSemantics:
        """Analyze a Go file into language-neutral semantics.

        Args:
            workspace: Workspace root directory.
            abs_path: Absolute file path.
            rel_path: Workspace-relative file path.
            content: Decoded file contents.

        Returns:
            Extracted Go file semantics.
        """
        package_name = self._package_name(content)
        package_identity = self._package_identity(workspace, abs_path, rel_path)
        imports = self._extract_imports(content)
        symbols = self._extract_symbols(content, package_name)
        entrypoints = [symbol.name for symbol in symbols if symbol.is_entrypoint]
        is_test_file = rel_path.endswith("_test.go")
        signature_summary = self._build_signature_summary(
            rel_path=rel_path,
            package_name=package_name,
            package_identity=package_identity,
            imports=imports,
            symbols=symbols,
            is_test_file=is_test_file,
        )

        provided_modules = [package_identity]
        rel_dir = Path(rel_path).parent.as_posix()
        if rel_dir and rel_dir != ".":
            provided_modules.append(rel_dir)

        return FileSemantics(
            rel_path=rel_path,
            language="Go",
            adapter_name=self.name,
            package_name=package_name,
            package_identity=package_identity,
            module_name=package_identity,
            provided_modules=self._dedupe(provided_modules),
            imports=imports,
            symbols=symbols,
            entrypoints=entrypoints,
            is_test_file=is_test_file,
            test_targets=[package_identity] if is_test_file else [],
            signature_summary=signature_summary,
        )

    def _package_name(self, content: str) -> str | None:
        """Extract the declared Go package name."""
        match = _PACKAGE_RE.search(content)
        return match.group(1) if match else None

    def _extract_imports(self, content: str) -> list[str]:
        """Extract imported package paths from single and block imports."""
        imports: list[str] = []
        lines = content.splitlines()
        in_block = False
        for line in lines:
            if in_block:
                stripped = line.strip()
                if _IMPORT_BLOCK_END_RE.match(stripped):
                    in_block = False
                    continue
                if not stripped or stripped.startswith("//"):
                    continue
                match = re.search(r'"([^"]+)"', stripped)
                if match:
                    imports.append(match.group(1))
                continue

            block_match = _IMPORT_BLOCK_START_RE.match(line)
            if block_match:
                in_block = True
                continue

            single_match = _IMPORT_SINGLE_RE.match(line)
            if single_match:
                imports.append(single_match.group(1))

        return self._dedupe(imports)

    def _extract_symbols(
        self,
        content: str,
        package_name: str | None,
    ) -> list[SymbolDef]:
        """Extract top-level funcs, methods, and type declarations."""
        symbols: list[SymbolDef] = []
        lines = content.splitlines()

        code_lines = self._blank_comments_and_literals(content).splitlines()
        for index, declaration in self._declarations(content, lines, code_lines):
            if declaration.lstrip().startswith("func "):
                func_match = _FUNC_RE.match(self._normalize_spaces(declaration))
                if not func_match:
                    continue
                receiver = func_match.group("receiver")
                name = func_match.group("name")
                receiver_type = self._receiver_type(receiver) if receiver else None
                is_entrypoint = not receiver and (
                    name == "init" or (name == "main" and package_name == "main")
                )
                kind = "method" if receiver else "function"
                qualified_name = name if not receiver_type else f"{receiver_type}.{name}"
                symbols.append(
                    SymbolDef(
                        name=name,
                        kind=kind,
                        qualified_name=qualified_name,
                        line=index + 1,
                        signature=declaration.strip(),
                        receiver=receiver_type,
                        is_entrypoint=is_entrypoint,
                    )
                )
                continue

            type_match = _TYPE_RE.match(self._type_header(declaration))
            if type_match:
                symbols.append(
                    SymbolDef(
                        name=type_match.group("name"),
                        kind=type_match.group("kind"),
                        qualified_name=type_match.group("name"),
                        line=index + 1,
                        signature=declaration.strip(),
                    )
                )
                continue

            fallback_match = _TYPE_FALLBACK_RE.match(self._normalize_spaces(declaration))
            if fallback_match:
                symbols.append(
                    SymbolDef(
                        name=fallback_match.group("name"),
                        kind="type",
                        qualified_name=fallback_match.group("name"),
                        line=index + 1,
                        signature=declaration.strip(),
                    )
                )

        return symbols

    def _declarations(
        self, content: str, lines: list[str], code_lines: list[str]
    ) -> Iterator[tuple[int, str]]:
        """Yield the line index and text of each top-level func and type declaration."""
        top_level = self._top_level_lines(content)
        for index, line in enumerate(lines):
            if index not in top_level:
                continue
            if _TYPE_BLOCK_START_RE.match(code_lines[index]):
                yield from self._grouped_types(lines, code_lines, index)
            elif line.lstrip().startswith(("func ", "type ")):
                yield index, self._collect_declaration(lines, code_lines, index)

    def _grouped_types(
        self, lines: list[str], code_lines: list[str], block_index: int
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
                declaration = self._collect_declaration(
                    text[first:position].splitlines(),
                    code[first:position].splitlines(),
                    0,
                )
                line_index = block_index + code.count("\n", 0, first)
                yield line_index, f"type {declaration.strip()}"
            if char == ")":
                return  # The end of the block.
            start = position + 1

    def _build_signature_summary(
        self,
        rel_path: str,
        package_name: str | None,
        package_identity: str,
        imports: list[str],
        symbols: list[SymbolDef],
        is_test_file: bool,
    ) -> str:
        """Build a Go-oriented signature summary for hub split context."""
        lines = [f"# Signatures from {rel_path}"]
        if package_name:
            lines.append(f"package {package_name}")
        lines.append(f"# package_identity: {package_identity}")
        if is_test_file:
            lines.append("# test_file: true")
        if imports:
            lines.append("")
            lines.append("## Imports")
            for imported in imports:
                lines.append(f'- "{imported}"')

        buckets = {
            "type": [],
            "struct": [],
            "interface": [],
            "function": [],
            "method": [],
        }
        entrypoints: list[str] = []
        for symbol in symbols:
            buckets.setdefault(symbol.kind, []).append(symbol.signature or symbol.name)
            if symbol.is_entrypoint:
                entrypoints.append(symbol.name)

        if entrypoints:
            lines.append("")
            lines.append("## Entrypoints")
            for entrypoint in entrypoints:
                lines.append(f"- {entrypoint}")

        for heading, key in (
            ("Structs", "struct"),
            ("Interfaces", "interface"),
            ("Types", "type"),
            ("Functions", "function"),
            ("Methods", "method"),
        ):
            values = buckets.get(key, [])
            if not values:
                continue
            lines.append("")
            lines.append(f"## {heading}")
            for value in values:
                lines.append(f"- {value}")

        return "\n".join(lines)

    def _top_level_lines(self, content: str) -> set[int]:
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

    def _blank_comments_and_literals(self, content: str) -> str:
        """Replace comments and literals with spaces, so that every line keeps its place."""
        return _GO_TOKEN_RE.sub(
            lambda match: match.group()
            if match.group() in "()[]{}"
            else re.sub(r"\S", " ", match.group()),
            content,
        )

    def _collect_declaration(
        self, lines: list[str], code_lines: list[str], start_index: int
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

    def _type_header(self, declaration: str) -> str:
        """Return a type declaration without its comments and type parameters."""
        header = self._normalize_spaces(self._blank_comments_and_literals(declaration))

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
                    return self._normalize_spaces(f"{header[:start]} {header[end + 1 :]}")
                return header  # An array or slice type.
        return header

    def _receiver_type(self, receiver: str) -> str:
        """Extract the receiver type name from a Go method receiver."""
        # Cut the type parameters first: they can contain spaces, as in "c *Cache[K, V]".
        pieces = receiver.split("[", 1)[0].split()
        type_part = pieces[-1] if pieces else receiver
        return type_part.lstrip("*")

    def _package_identity(self, workspace: Path, abs_path: Path, rel_path: str) -> str:
        """Resolve the import-style package identity for a Go file."""
        module_path, module_root = self._find_go_module(workspace, abs_path)
        if module_root is not None:
            rel_dir = abs_path.parent.relative_to(module_root).as_posix()
        else:
            rel_dir = Path(rel_path).parent.as_posix()
        if rel_dir in {"", "."}:
            return module_path or f"go:{Path(rel_path).stem}"
        if module_path:
            return f"{module_path}/{rel_dir}"
        return f"go:{rel_dir}"

    @lru_cache(maxsize=64)
    def _find_go_module(self, workspace: Path, abs_path: Path) -> tuple[str | None, Path | None]:
        """Find the nearest Go module path and module root for a file."""
        current = abs_path.parent
        workspace_resolved = workspace.resolve()
        while True:
            go_mod = current / "go.mod"
            if go_mod.is_file():
                try:
                    for line in go_mod.read_text(encoding="utf-8").splitlines():
                        stripped = line.strip()
                        if stripped.startswith("module "):
                            return stripped.split(None, 1)[1].strip(), current
                except OSError:
                    return None, None
            if current == workspace_resolved or current.parent == current:
                return None, None
            current = current.parent

    def _normalize_spaces(self, text: str) -> str:
        """Normalize whitespace for declaration parsing."""
        return " ".join(text.split())

    def _dedupe(self, values: list[str]) -> list[str]:
        """Deduplicate strings while preserving order."""
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            if not value or value in seen:
                continue
            seen.add(value)
            result.append(value)
        return result
