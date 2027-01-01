"""Exercise TypeScript import identities without executing any project code."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from repobrain_engine.hub.language_adapters.typescript_adapter import (
    TypeScriptLanguageAdapter,
)


class TypeScriptRootImportsTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.adapter = TypeScriptLanguageAdapter()

    def analyze(self, relative, source):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return self.adapter.analyze(self.root, path, relative, path.read_text(encoding="utf-8"))

    def test_directory_and_explicit_index_have_the_same_root_identity(self):
        root = self.analyze("index.ts", "export const value = 1;")
        for path, specifier in [
            ("app.ts", "."),
            ("src/app.ts", ".."),
            ("src/ui/app.ts", "../../"),
            ("src/app.ts", "../index"),
            ("src/app.ts", "../index.ts"),
        ]:
            with self.subTest(path=path, specifier=specifier):
                app = self.analyze(path, f'import {{ value }} from "{specifier}";')
                self.assertEqual(app.imports, ["index"])
                self.assertIn(app.imports[0], root.provided_modules)

    def test_nested_and_external_imports_keep_their_identities(self):
        nested = self.analyze("src/lib/index.ts", "export const value = 1;")
        app = self.analyze("src/app.ts", 'import "./lib";\nimport "./helper.ts";\nimport "@scope/pkg";')
        self.assertEqual(app.imports, ["src/lib", "src/helper", "@scope/pkg"])
        self.assertIn(app.imports[0], nested.provided_modules)
