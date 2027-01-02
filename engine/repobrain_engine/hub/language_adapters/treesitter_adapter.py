"""Tree-sitter backed semantic adapter for multi-language repositories.

Covers Rust, Java, C, C++, C#, Ruby, Kotlin, PHP, and Swift using
``tree-sitter-language-pack`` so knowledge graphs, module grouping, and
signature summaries work accurately beyond Python/Go/TypeScript.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from repobrain_engine.hub._source_paths import is_test_path
from repobrain_engine.hub.language_adapters.base import FileSemantics, SymbolDef

_SUFFIX_TO_SPEC: dict[str, tuple[str, str]] = {
    ".rs": ("rust", "Rust"),
    ".java": ("java", "Java"),
    ".c": ("c", "C"),
    ".h": ("c", "C"),
    ".cpp": ("cpp", "C++"),
    ".cc": ("cpp", "C++"),
    ".cxx": ("cpp", "C++"),
    ".hpp": ("cpp", "C++"),
    ".hh": ("cpp", "C++"),
    ".hxx": ("cpp", "C++"),
    ".cs": ("csharp", "C#"),
    ".rb": ("ruby", "Ruby"),
    ".kt": ("kotlin", "Kotlin"),
    ".kts": ("kotlin", "Kotlin"),
    ".php": ("php", "PHP"),
    ".swift": ("swift", "Swift"),
}

_IDENTIFIER_NODE_TYPES = frozenset({
    "identifier",
    "type_identifier",
    "simple_identifier",
    "constant",
    "name",
    "field_identifier",
})


def is_treesitter_available() -> bool:
    """Return True if ``tree-sitter-language-pack`` is importable."""
    try:
        import tree_sitter_language_pack  # noqa: F401

        return True
    except ImportError:
        return False


def _node_text(node: Any, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _first_line(node: Any, source_bytes: bytes) -> str:
    text = _node_text(node, source_bytes).strip()
    first = text.splitlines()[0].strip() if text else ""
    return first[:160]


def _find_child_name(node: Any, source_bytes: bytes) -> str | None:
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return _node_text(name_node, source_bytes).strip()
    declarator = node.child_by_field_name("declarator")
    if declarator is not None:
        return _extract_c_declarator_name(declarator, source_bytes)
    for child in node.children:
        if child.type in _IDENTIFIER_NODE_TYPES:
            return _node_text(child, source_bytes).strip()
    return None


def _extract_c_declarator_name(node: Any, source_bytes: bytes) -> str | None:
    """Walk nested C/C++ declarators to recover the defined function/symbol name."""
    if node.type in {"identifier", "field_identifier", "qualified_identifier", "destructor_name"}:
        text = _node_text(node, source_bytes).strip()
        return text.rsplit("::", 1)[-1] if "::" in text else text
    inner = node.child_by_field_name("declarator")
    if inner is not None:
        found = _extract_c_declarator_name(inner, source_bytes)
        if found:
            return found
    for child in node.children:
        if child.type in {
            "identifier",
            "field_identifier",
            "qualified_identifier",
            "function_declarator",
            "pointer_declarator",
            "reference_declarator",
        }:
            found = _extract_c_declarator_name(child, source_bytes)
            if found:
                return found
    return None


def _has_real_syntax_error(node: Any, ts_lang: str) -> bool:
    """Return True if *node* contains a genuine syntax error.

    Some Kotlin tree-sitter grammar builds emit a benign missing
    ``_automatic_semicolon`` token inside valid single-line class/block
    declarations (e.g. ``class Engine { fun run() {} }``). Ignore only that
    specific missing-semicolon artifact while still surfacing all ``ERROR``
    nodes and every other missing token.
    """
    if not getattr(node, "has_error", False):
        return False
    stack = [node]
    while stack:
        current = stack.pop()
        if getattr(current, "is_error", False) or current.type == "ERROR":
            return True
        if getattr(current, "is_missing", False):
            if not (ts_lang == "kotlin" and current.type == "_automatic_semicolon"):
                return True
            continue
        for child in getattr(current, "children", ()):
            if getattr(child, "has_error", False) or getattr(child, "is_missing", False) or getattr(child, "is_error", False):
                stack.append(child)
    return False


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


class TreeSitterLanguageAdapter:
    """Semantic language adapter backed by ``tree-sitter-language-pack``."""

    name = "tree-sitter"
    supported_suffixes: frozenset[str] = frozenset(_SUFFIX_TO_SPEC)

    def analyze(
        self,
        workspace: Path,
        abs_path: Path,
        rel_path: str,
        content: str,
    ) -> FileSemantics:
        del workspace
        suffix = abs_path.suffix.lower()
        ts_lang, language_label = _SUFFIX_TO_SPEC[suffix]

        from tree_sitter_language_pack import get_parser

        # Create a fresh Parser per call for thread safety under asyncio.to_thread;
        # Language grammars are cached internally by tree_sitter_language_pack.
        parser = get_parser(ts_lang)
        source_bytes = content.encode("utf-8", errors="replace")
        tree = parser.parse(source_bytes)
        root = tree.root_node

        package_name: str | None = None
        imports: list[str] = []
        symbols: list[SymbolDef] = []
        entrypoints: list[str] = []

        package_box: list[str | None] = [None]
        self._walk(
            root,
            ts_lang=ts_lang,
            source_bytes=source_bytes,
            rel_path=rel_path,
            imports=imports,
            symbols=symbols,
            entrypoints=entrypoints,
            package_box=package_box,
            owner=None,
        )
        package_name = package_box[0]

        is_test = is_test_path(rel_path)
        package_identity, provided_modules = self._derive_module_identities(
            ts_lang=ts_lang,
            rel_path=rel_path,
            package_name=package_name,
            symbols=symbols,
        )
        normalized_imports = _dedupe(
            self._normalize_imports(ts_lang=ts_lang, rel_path=rel_path, raw_imports=imports)
        )
        signature_summary = self._build_signature_summary(
            rel_path=rel_path,
            language=language_label,
            package_name=package_name,
            symbols=symbols,
            content=content,
        )
        parse_error = (
            f"tree-sitter reported syntax errors in {rel_path}"
            if _has_real_syntax_error(root, ts_lang)
            else None
        )

        return FileSemantics(
            rel_path=rel_path,
            language=language_label,
            adapter_name=self.name,
            package_name=package_name,
            package_identity=package_identity,
            module_name=package_identity,
            provided_modules=_dedupe(provided_modules),
            imports=normalized_imports,
            symbols=symbols,
            entrypoints=_dedupe(entrypoints),
            is_test_file=is_test,
            test_targets=[package_identity] if is_test and package_identity else [],
            signature_summary=signature_summary,
            parse_error=parse_error,
        )

    def _walk(
        self,
        node: Any,
        *,
        ts_lang: str,
        source_bytes: bytes,
        rel_path: str,
        imports: list[str],
        symbols: list[SymbolDef],
        entrypoints: list[str],
        package_box: list[str | None],
        owner: str | None,
    ) -> None:
        ntype = node.type

        # --- Package / namespace declarations ---
        if ntype in {"package_declaration", "package_header", "namespace_declaration", "namespace_definition"}:
            pkg = self._extract_package_name(node, source_bytes)
            if pkg and package_box[0] is None:
                package_box[0] = pkg

        # --- Imports / includes / requires ---
        if ntype in {
            "use_declaration",
            "import_declaration",
            "import_header",
            "using_directive",
            "preproc_include",
            "namespace_use_declaration",
        }:
            imports.extend(self._extract_imports(ts_lang, node, source_bytes))
            return
        if ts_lang == "ruby" and ntype == "call":
            req = self._extract_ruby_require(node, source_bytes)
            if req:
                imports.append(req)
                return

        # --- Rust impl blocks establish receiver context for nested methods ---
        if ts_lang == "rust" and ntype == "impl_item":
            type_node = node.child_by_field_name("type")
            impl_owner = _node_text(type_node, source_bytes).strip() if type_node is not None else owner
            for child in node.children:
                self._walk(
                    child,
                    ts_lang=ts_lang,
                    source_bytes=source_bytes,
                    rel_path=rel_path,
                    imports=imports,
                    symbols=symbols,
                    entrypoints=entrypoints,
                    package_box=package_box,
                    owner=impl_owner,
                )
            return

        # --- Type / container declarations ---
        type_kind = self._classify_type_node(ts_lang, ntype, node, source_bytes)
        if type_kind is not None:
            name = _find_child_name(node, source_bytes)
            if name:
                qualified = f"{owner}.{name}" if owner else name
                symbols.append(
                    SymbolDef(
                        name=name,
                        kind=type_kind,
                        qualified_name=qualified,
                        line=node.start_point[0] + 1,
                        signature=_first_line(node, source_bytes),
                        receiver=owner,
                    )
                )
                next_owner = qualified
            else:
                next_owner = owner
            for child in node.children:
                self._walk(
                    child,
                    ts_lang=ts_lang,
                    source_bytes=source_bytes,
                    rel_path=rel_path,
                    imports=imports,
                    symbols=symbols,
                    entrypoints=entrypoints,
                    package_box=package_box,
                    owner=next_owner,
                )
            return

        # --- Function / method declarations ---
        if ntype in {
            "function_item",
            "function_definition",
            "function_declaration",
            "method_declaration",
            "method",
            "singleton_method",
        }:
            name = _find_child_name(node, source_bytes)
            if name:
                is_method = owner is not None or ntype in {"method_declaration", "singleton_method"}
                kind = "method" if is_method else "function"
                is_entry = name == "main"
                if is_entry:
                    entrypoints.append(name)
                symbols.append(
                    SymbolDef(
                        name=name,
                        kind=kind,
                        qualified_name=f"{owner}.{name}" if owner else name,
                        line=node.start_point[0] + 1,
                        signature=_first_line(node, source_bytes),
                        receiver=owner,
                        is_entrypoint=is_entry,
                    )
                )
            return

        # --- Rust mod item ---
        if ts_lang == "rust" and ntype == "mod_item":
            mod_name = _find_child_name(node, source_bytes)
            if mod_name:
                # External `mod foo;` references a sibling module file.
                has_body = any(c.type == "declaration_list" for c in node.children)
                if not has_body:
                    imports.append(mod_name)
                else:
                    symbols.append(
                        SymbolDef(
                            name=mod_name,
                            kind="module",
                            qualified_name=f"{owner}::{mod_name}" if owner else mod_name,
                            line=node.start_point[0] + 1,
                            signature=_first_line(node, source_bytes),
                            receiver=owner,
                        )
                    )

        for child in node.children:
            self._walk(
                child,
                ts_lang=ts_lang,
                source_bytes=source_bytes,
                rel_path=rel_path,
                imports=imports,
                symbols=symbols,
                entrypoints=entrypoints,
                package_box=package_box,
                owner=owner,
            )

    @staticmethod
    def _classify_type_node(ts_lang: str, ntype: str, node: Any, source_bytes: bytes) -> str | None:
        if ntype in {"struct_item", "struct_specifier", "struct_declaration"}:
            return "struct"
        if ntype in {"enum_item", "enum_specifier", "enum_declaration"}:
            return "enum"
        if ntype in {"trait_item", "trait_declaration", "interface_declaration", "protocol_declaration"}:
            return "interface"
        if ntype in {"record_declaration"}:
            return "class"
        if ntype in {"class_declaration", "class_specifier", "class", "object_declaration"}:
            if ts_lang == "swift":
                text = _first_line(node, source_bytes)
                if text.startswith("struct "):
                    return "struct"
                if text.startswith("enum "):
                    return "enum"
                if text.startswith("protocol "):
                    return "interface"
            return "class"
        if ts_lang == "ruby" and ntype == "module":
            return "module"
        return None

    @staticmethod
    def _extract_package_name(node: Any, source_bytes: bytes) -> str | None:
        text = _first_line(node, source_bytes)
        match = re.match(r"^(?:package|namespace)\s+([A-Za-z0-9_.:\\]+)", text)
        if not match:
            return None
        return match.group(1).rstrip(";{").strip()

    @staticmethod
    def _split_top_level_commas(text: str) -> list[str]:
        parts: list[str] = []
        depth = 0
        start = 0
        for idx, ch in enumerate(text):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append(text[start:idx])
                start = idx + 1
        parts.append(text[start:])
        return parts

    @staticmethod
    def _strip_rust_comments(expr: str) -> str:
        """Remove Rust line and block comments while preserving token boundaries."""
        if "/" not in expr:
            return expr
        out: list[str] = []
        i = 0
        n = len(expr)
        while i < n:
            if expr.startswith("//", i):
                newline = expr.find("\n", i + 2)
                i = n if newline == -1 else newline
                out.append(" ")
            elif expr.startswith("/*", i):
                depth = 1
                i += 2
                while i < n and depth > 0:
                    if expr.startswith("/*", i):
                        depth += 1
                        i += 2
                    elif expr.startswith("*/", i):
                        depth -= 1
                        i += 2
                    else:
                        i += 1
                out.append(" ")
            else:
                out.append(expr[i])
                i += 1
        return "".join(out)

    @classmethod
    def _expand_rust_use_tree(cls, expr: str, prefix: str = "") -> list[str]:
        cleaned = cls._strip_rust_comments(expr).strip()
        if not cleaned:
            return []

        if "{" not in cleaned and "}" not in cleaned:
            leaf = re.split(r"\s+as\s+", cleaned, maxsplit=1)[0].strip()
            leaf = re.sub(r"\s*::\s*", "::", leaf)
            if not leaf:
                return []
            if leaf == "self":
                return [prefix] if prefix else []
            return [f"{prefix}::{leaf}"] if prefix else [leaf]

        open_idx = cleaned.find("{")
        if open_idx == -1 or not cleaned.endswith("}"):
            fallback = re.split(r"\s+as\s+", cleaned, maxsplit=1)[0].strip()
            return [fallback] if fallback else []

        # Verify that the opening brace matches the trailing closing brace.
        depth = 0
        for idx in range(open_idx, len(cleaned)):
            ch = cleaned[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and idx != len(cleaned) - 1:
                    fallback = re.split(r"\s+as\s+", cleaned, maxsplit=1)[0].strip()
                    return [fallback] if fallback else []
        if depth != 0:
            fallback = re.split(r"\s+as\s+", cleaned, maxsplit=1)[0].strip()
            return [fallback] if fallback else []

        head = re.sub(r"\s*::\s*", "::", cleaned[:open_idx].strip())
        if head.endswith("::"):
            head = head[:-2].strip()
        inner = cleaned[open_idx + 1 : -1]

        if prefix and head:
            next_prefix = f"{prefix}::{head}"
        else:
            next_prefix = head or prefix

        results: list[str] = []
        if next_prefix:
            results.append(next_prefix)
        for item in cls._split_top_level_commas(inner):
            for expanded in cls._expand_rust_use_tree(item, next_prefix):
                if expanded not in results:
                    results.append(expanded)
        return results

    @staticmethod
    def _extract_imports(ts_lang: str, node: Any, source_bytes: bytes) -> list[str]:
        text = _node_text(node, source_bytes).strip()
        if ts_lang in {"c", "cpp"}:
            # Match from the start: the node text can end in a comment naming another include.
            match = re.match(r'#[ \t]*include\s*[<"]([^>"]+)[>"]', text)
            return [match.group(1)] if match else []
        if ts_lang == "rust":
            body = re.sub(r"^(?:pub(?:\([^)]*\))?\s+)?use\s+", "", text).rstrip(";").strip()
            return TreeSitterLanguageAdapter._expand_rust_use_tree(body)
        if ts_lang in {"java", "kotlin"}:
            clean = re.sub(r"^import\s+(?:static\s+)?", "", text).rstrip(";").strip()
            clean = clean.split(" as ")[0].strip()
            return [clean] if clean else []
        if ts_lang == "csharp":
            clean = re.sub(r"^(?:global\s+)?using\s+(?:static\s+)?", "", text).rstrip(";").strip()
            if "=" in clean:
                clean = clean.split("=", 1)[1].strip()
            return [clean] if clean else []
        if ts_lang == "php":
            clean = re.sub(r"^use\s+(?:function\s+|const\s+)?", "", text).rstrip(";").strip()
            clean = re.split(r"\s+(?i:as)\s+", clean, maxsplit=1)[0].strip()
            normalized = clean.replace("\\", ".").strip(".")
            return [normalized] if normalized else []
        if ts_lang == "swift":
            clean = re.sub(
                r"^import\s+(?:(?:class|struct|enum|protocol|func|typealias)\s+)?",
                "",
                text,
            ).strip()
            return [clean] if clean else []
        return []

    @staticmethod
    def _extract_ruby_require(node: Any, source_bytes: bytes) -> str | None:
        text = _first_line(node, source_bytes)
        match = re.match(r"""^require(?:_relative)?\s*\(?\s*['"]([^'"]+)['"]""", text)
        return match.group(1) if match else None

    @staticmethod
    def _derive_module_identities(
        *,
        ts_lang: str,
        rel_path: str,
        package_name: str | None,
        symbols: list[SymbolDef],
    ) -> tuple[str | None, list[str]]:
        rel_no_ext = rel_path.rsplit(".", 1)[0]
        slash_id = rel_no_ext.replace("\\", "/")
        dot_id = slash_id.replace("/", ".")
        provided = [dot_id, slash_id, Path(rel_path).name]

        if ts_lang == "rust":
            stem = Path(rel_path).stem
            parent_parts = [p for p in Path(rel_path).parent.parts if p not in {".", "src"}]
            mod_parts = parent_parts if stem in {"mod", "lib", "main"} else [*parent_parts, stem]
            if mod_parts:
                rust_path = "::".join(mod_parts)
                provided.extend([rust_path, f"crate::{rust_path}", mod_parts[-1]])
                for sym in symbols:
                    if sym.kind in {"struct", "enum", "interface", "function"}:
                        provided.append(f"crate::{rust_path}::{sym.name}")
                        provided.append(f"{rust_path}::{sym.name}")
                return f"crate::{rust_path}", provided
            return dot_id, provided

        if package_name:
            identity = (
                package_name.replace("\\", ".").strip(".")
                if ts_lang == "php"
                else package_name
            )
            if identity:
                provided.append(identity)
                for sym in symbols:
                    if sym.kind in {"class", "interface", "enum", "struct"}:
                        provided.append(f"{identity}.{sym.name}")
                return identity, provided

        return dot_id, provided

    @staticmethod
    def _normalize_imports(*, ts_lang: str, rel_path: str, raw_imports: list[str]) -> list[str]:
        normalized: list[str] = []
        parent = Path(rel_path).parent
        for imp in raw_imports:
            if not imp:
                continue
            normalized.append(imp)
            if ts_lang == "rust":
                # Also emit the parent module path for `crate::a::b::Symbol` imports.
                parts = imp.split("::")
                if len(parts) >= 2:
                    normalized.append("::".join(parts[:-1]))
                    if parts[0] in {"crate", "super", "self"} and len(parts) >= 3:
                        normalized.append("::".join(parts[1:-1]))
            elif ts_lang in {"c", "cpp"} and "/" not in imp and parent != Path(".") or ts_lang == "ruby" and not imp.startswith("/") and parent != Path("."):
                normalized.append((parent / imp).as_posix())
        return normalized

    @staticmethod
    def _build_signature_summary(
        *,
        rel_path: str,
        language: str,
        package_name: str | None,
        symbols: list[SymbolDef],
        content: str,
    ) -> str:
        lines = [f"# Summary from {rel_path}", f"# language: {language}"]
        if package_name:
            lines.append(f"# package: {package_name}")
        if symbols:
            lines.append("")
            for sym in symbols[:60]:
                sig = sym.signature or f"{sym.kind} {sym.name}"
                line_tag = f"  # L{sym.line}" if sym.line else ""
                lines.append(f"- [{sym.kind}] {sig}{line_tag}")
            return "\n".join(lines)
        preview = [line.rstrip() for line in content.splitlines() if line.strip()][:20]
        if preview:
            lines.append("")
            lines.extend(preview)
        return "\n".join(lines)
