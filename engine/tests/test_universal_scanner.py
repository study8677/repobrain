"""Contract tests for the offset-preserving, dependency-free lexer."""

import re

import pytest
from repobrain_engine.hub._guardrail_matchers import strip_comments_and_strings

SLASH = [
    "js", "jsx", "ts", "tsx", "mjs", "cjs", "go", "rs", "java", "kt", "kts",
    "c", "h", "cc", "cpp", "cxx", "hpp", "cs", "swift", "php", "dart", "scala",
    "zig", "m", "mm", "sol", "groovy", "proto", "css", "scss", "less", "jsonc",
]
HASH = [
    "py", "pyi", "sh", "bash", "zsh", "rb", "pl", "pm", "r", "R", "yaml", "yml",
    "toml", "ex", "exs", "jl", "ps1", "tf", "hcl",
]
DASH = ["sql", "lua", "hs", "ada", "adb", "elm", "vhdl"]
SEMI = ["lisp", "cl", "clj", "cljs", "scm", "rkt", "asm", "s", "ini"]
MARKUP = ["html", "htm", "xml", "svg", "vue", "svelte", "md"]


def assert_masked(path, span):
    """Check every offset, including Unicode, tabs and mixed line endings."""
    before, after = "π\t= ", "\r\n  keep(x)\r"
    expected = before + re.sub(r"[^\r\n]", " ", span) + after
    assert strip_comments_and_strings(before + span + after, path) == expected


@pytest.mark.parametrize("ext", SLASH)
def test_slash_profiles(ext):
    path = f"lib/code.{ext}"
    assert_masked(path, """/* "round()\r\n\t🚀 // round()" */""")
    assert_masked(path, "// 'round() /*")
    assert_masked(path, '"https://example/round()/*"')
    assert_masked(path, "'/'")
    assert_masked(path, "`round()\r\n// round()`")
    # '#' may be a directive, selector, private field or attribute.
    if ext != "php":
        assert strip_comments_and_strings("#id keep()", path) == "#id keep()"


@pytest.mark.parametrize("path", [f"lib/code.{ext}" for ext in HASH] + [
    "Dockerfile", "build/Makefile", r"build\Dockerfile.dev", "Makefile.local",
])
def test_hash_profiles(path):
    assert_masked(path, "# 'round()")
    assert_masked(path, '"""round()\r\n# round()\rround()"""')
    assert_masked(path, "'''round()\n# round()'''")
    assert_masked(path, "'#round()'")
    assert_masked(path, '"#round()"')
    if not path.endswith((".tf", ".hcl")):
        assert strip_comments_and_strings("a // keep()", path) == "a // keep()"


@pytest.mark.parametrize("ext", DASH)
def test_dash_profiles(ext):
    path = f"query.{ext}"
    assert_masked(path, "-- 'round()")
    assert_masked(path, "/* round()\rround() */")
    assert_masked(path, "'-- round()'")
    assert strip_comments_and_strings("a; keep()", path) == "a; keep()"


@pytest.mark.parametrize("ext", SEMI)
def test_semicolon_profiles(ext):
    assert_masked(f"file.{ext}", "; round()")
    assert_masked(f"file.{ext}", '"; round()"')


@pytest.mark.parametrize("ext", MARKUP)
def test_markup_profiles(ext):
    source = """<!-- <script>round()</script> -->
<a href="https://host/round()">don't</a>
<SCRIPT title='x > y' lang='ts'>// round()
`round()`; keep(); /* round() */</SCRIPT>
<style>p { color: #fff; content: 'round()'; } /* round() */</style>
<script>keep()</script>"""
    code = strip_comments_and_strings(source, f"app.{ext}")
    assert "round" not in code
    assert "#fff" in code
    assert len(source) == len(code)
    assert [m.start() for m in re.finditer("keep", source)] == [m.start() for m in re.finditer("keep", code)]


@pytest.mark.parametrize(("path", "literal"), [
    ("code.PY", r'''rf"""round("x")\n# round()"""'''),
    ("code.py", r"""'can\'t # round()'"""),
    ("code.js", r'"escaped \" // round()"'),
    ("code.js", "//"),
    ("code.ts", r"/a\/b[/'\]]round(x)/gi"),
    ("code.js", "`test ${/'/.test(value)}`"),
    ("code.jsx", "`escaped \\` ${round(x)}\nround()`"),
    ("code.go", "`round()\\`"),
    ("code.rs", 'r##"round("a") "# round()"##'),
    ("code.rs", 'br"round()\\"'),
    ("code.rs", "/* /* round() */ round() */"),
    ("code.swift", '##"round("s")"##'),
    ("code.ts", '`outer ${ {foo: "`", bar: `round() ${round()}`} /* } */ } text`'),
    ("code.sh", "<<'EOF'\nround()\nEOF"),
    ("code.rb", "<<~TEXT\n  round()\n  TEXT"),
    ("code.php", "<<<'LABEL'\r\nround()\r\nLABEL"),
    ("code.cpp", 'u8R"TAG(a "round()"\n)TAG"'),
    ("code.cs", '@"c:\\tmp\\ ""round()"" \\"'),
    ("code.cs", '$@"round()\n{round(x)}"'),
    ("code.java", '"""round("a")\nround()"""'),
    ("code.php", "# round()"),
    ("code.rb", "`round()`"),
    ("code.ps1", "<# round()\r\n# round() #>"),
    ("code.ps1", '"escaped `" round()"'),
    ("code.tf", "// round()"),
    ("code.hcl", "/* round() */"),
    ("code.jl", "#= round() #= nested =# round() =#"),
    ("code.sql", "'can''t -- round()'"),
    ("code.sql", "$body$ 'round()' round() $body$"),
    ("code.lua", "--[[ round()\nround() ]]"),
    ("code.lua", "--[==[ round() ]] round() ]==]"),
    ("code.lua", "[=[ round() ]=]"),
    ("code.hs", "{- {- nested -} round() -}"),
    ("code.elm", "{- round() -}"),
    ("code.scm", "#| round() |#"),
])
def test_distinct_literal_and_block_forms(path, literal):
    assert_masked(path, literal)


@pytest.mark.parametrize("path", ["a.xyz", "unknown", "/src/.file", "src/code.unlisted"])
def test_generic_scans_every_file(path):
    for span in ["// round()", "# round()", "/* round()\nround() */", "'round()'", '"round()"', "`round()`"]:
        assert_masked(path, span)
    source = "one(); two(); a--\nkeep()"
    assert strip_comments_and_strings(source, path) == source


@pytest.mark.parametrize(("path", "source"), [
    ("code.cpp", "auto x = 1'000; keep();"),
    ("code.js", "total / round(x) / 2; value /= round(y);"),
    ("code.ts", "values[i] / round(x) / count(); i++ / round(y) / 2;"),
    ("code.rs", "fn f<'a>(s: &'a str) { keep(); }"),
    ("code.sh", 'echo $#; echo ${#argv}; keep()'),
    ("code.lisp", "'(a b) keep()"),
    ("code.py", ""),
])
def test_non_string_punctuation_and_empty_input(path, source):
    assert strip_comments_and_strings(source, path) == source


def test_js_regex_and_division_after_comments():
    comment = "/* note */"
    literal = "/round(x)/i"
    code = f"return {comment} {literal}; total {comment} / round(y) / 2;"
    expected = code.replace(comment, " " * len(comment)).replace(literal, " " * len(literal))
    assert strip_comments_and_strings(code, "code.js") == expected


def test_ruby_documentation():
    assert strip_comments_and_strings("=begin\nround()\n=end\nkeep()", "code.rb").strip() == "keep()"


def test_large_unclosed_comment_masks_to_eof_without_recursion():
    source = "start(); /* " + "round(x)\r\n" * 20000
    assert strip_comments_and_strings(source, "large.xyz") == "start();    " + "        \r\n" * 20000
