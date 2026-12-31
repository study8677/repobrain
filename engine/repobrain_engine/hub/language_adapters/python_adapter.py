"""Python semantic adapter for hub knowledge graph and grouping."""
from __future__ import annotations

import ast
import re
import tokenize
from pathlib import Path

from repobrain_engine.hub._semantic_cache import current_cache, digest, function_spans
from repobrain_engine.hub._source_paths import is_test_path
from repobrain_engine.hub.language_adapters.base import FileSemantics, SymbolDef


class PythonLanguageAdapter:
    """Analyze Python files into language-neutral semantic records."""

    name = "python"
    supported_suffixes: frozenset[str] = frozenset({".py"})

    def analyze(
        self,
        workspace: Path,
        abs_path: Path,
        rel_path: str,
        content: str,
    ) -> FileSemantics:
        """Analyze a Python file using the stdlib AST parser.

        Args:
            workspace: Workspace root directory.
            abs_path: Absolute file path.
            rel_path: Workspace-relative file path.
            content: Decoded file contents.

        Returns:
            Extracted Python file semantics.
        """
        cache = current_cache.get()
        if cache is not None and cache.root != workspace:
            cache = None
        content = content.removeprefix("\ufeff")
        module_name = self._module_name(rel_path)
        package_name = (
            module_name[:-9]
            if module_name.endswith(".__init__")
            else module_name.rpartition(".")[0] or module_name
        )
        provided_modules = self._provided_modules(module_name, rel_path)
        is_test_file = is_test_path(rel_path)

        try:
            tree = ast.parse(content, filename=rel_path)
        except SyntaxError as exc:
            if cache is not None:
                cache.spans[rel_path] = (digest(content.removesuffix("\n")), [])
            return FileSemantics(
                rel_path=rel_path,
                language="Python",
                adapter_name=self.name,
                package_name=package_name,
                package_identity=module_name,
                module_name=module_name,
                provided_modules=provided_modules,
                imports=[],
                symbols=[],
                entrypoints=[],
                is_test_file=is_test_file,
                test_targets=[module_name] if is_test_file else [],
                signature_summary=self._fallback_signature_summary(rel_path, content),
                parse_error=str(exc),
            )

        if cache is not None:
            # Contract extraction joins splitlines(), dropping the final terminator.
            cache.spans[rel_path] = (digest(content.removesuffix("\n")), function_spans(tree))
        imports: list[str] = []
        symbols: list[SymbolDef] = []
        entrypoints: list[str] = []
        source_lines = self._source_lines(content)
        summary = [f"# Signatures from {rel_path}\n"]

        for node in ast.iter_child_nodes(tree):
            if isinstance(node, ast.ImportFrom):
                imports.extend(self._imported_modules(node, rel_path))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    imports.append(alias.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                is_class = isinstance(node, ast.ClassDef)
                is_entrypoint = not is_class and node.name == "main" and self._has_main_guard(tree)
                if is_entrypoint:
                    entrypoints.append(node.name)
                signature = self._signature(source_lines, node)
                symbols.append(
                    SymbolDef(
                        name=node.name,
                        kind="class" if is_class else "function",
                        qualified_name=node.name,
                        line=node.lineno,
                        signature=signature,
                        bases=[ast.unparse(base) for base in node.bases] if is_class else [],
                        is_entrypoint=is_entrypoint,
                    )
                )
                if signature or is_class:
                    summary.append(signature or f"class {node.name}:")
                doc = ast.get_docstring(node)
                if doc:
                    summary.append(f'    """{doc.splitlines()[0].strip()}"""')
                if is_class:
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            method = self._signature(source_lines, item)
                            if method:
                                summary.append(f"    {method.strip()}")
                summary.append("")

        return FileSemantics(
            rel_path=rel_path,
            language="Python",
            adapter_name=self.name,
            package_name=package_name,
            package_identity=module_name,
            module_name=module_name,
            provided_modules=provided_modules,
            imports=self._dedupe(imports),
            symbols=symbols,
            entrypoints=self._dedupe(entrypoints),
            is_test_file=is_test_file,
            test_targets=[module_name] if is_test_file else [],
            signature_summary="\n".join(summary).strip(),
        )

    def _module_name(self, rel_path: str) -> str:
        """Convert a Python path into its import-style module name."""
        rel_no_ext = rel_path[:-3]
        return rel_no_ext.replace("/", ".").replace("\\", ".")

    def _imported_modules(self, node: ast.ImportFrom, rel_path: str) -> list[str]:
        """Return the modules named by a ``from`` import, with relative ones resolved."""
        module = node.module or ""
        if node.level:
            package = Path(rel_path).parent.parts
            parents = node.level - 1
            if parents > len(package):
                return [module]
            module = ".".join([*package[: len(package) - parents], *filter(None, [module])])
        if node.module:
            return [module]
        # "from . import a, b" names the submodules, not the package.
        return [".".join(filter(None, [module, alias.name])) for alias in node.names if alias.name != "*"]

    def _provided_modules(self, module_name: str, rel_path: str) -> list[str]:
        """Build module aliases preserved from the legacy Python grouping logic."""
        provided = [module_name, Path(rel_path).stem]
        if module_name.endswith(".__init__"):
            provided.append(module_name[:-9])
        if module_name.startswith("src."):
            provided.append(module_name[4:])
        return self._dedupe(provided)

    def _has_main_guard(self, tree: ast.Module) -> bool:
        """Detect a ``if __name__ == '__main__'`` execution guard."""
        for node in ast.iter_child_nodes(tree):
            if not isinstance(node, ast.If):
                continue
            test = node.test
            if not isinstance(test, ast.Compare):
                continue
            if len(test.ops) != 1 or len(test.comparators) != 1:
                continue
            if not isinstance(test.ops[0], ast.Eq):
                continue
            left = test.left
            right = test.comparators[0]
            if (
                isinstance(left, ast.Name)
                and left.id == "__name__"
                and isinstance(right, ast.Constant)
                and right.value == "__main__"
            ):
                return True
            if (
                isinstance(right, ast.Name)
                and right.id == "__name__"
                and isinstance(left, ast.Constant)
                and left.value == "__main__"
            ):
                return True
        return False

    def _fallback_signature_summary(self, rel_path: str, content: str) -> str:
        """Return a compact fallback summary when AST parsing fails."""
        lines = content.splitlines()[:100]
        return f"# Signatures from {rel_path}\n\n" + "\n".join(lines)

    def _source_lines(self, content: str) -> list[str]:
        """Split where the Python parser does, so that ``node.lineno`` stays aligned.

        ``str.splitlines`` also splits on form feeds and Unicode line separators.
        """
        return re.split(r"\r\n|\r|\n", content)

    def _signature(
        self,
        lines: list[str],
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> str:
        """Return a definition's source up to the line whose colon ends its header."""
        start = node.lineno - 1
        depth = 0
        lambdas = 0
        source = (f"{lines[i]}\n" for i in range(start, len(lines)))
        for token in tokenize.generate_tokens(lambda: next(source, "")):
            if token.string == "lambda" and depth == 0:
                lambdas += 1
            if token.type != tokenize.OP:
                continue
            if token.string in "([{":
                depth += 1
            elif token.string in ")]}":
                depth -= 1
            elif token.string == ":" and depth == 0:
                if lambdas:  # A lambda in the return annotation has its own colon.
                    lambdas -= 1
                    continue
                return "\n".join(lines[start : start + token.start[0]])
        return lines[start]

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
