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


@pytest.mark.parametrize("literal", [
    'f"{{escaped}} {len("don\'t")}"',
    'f"""{foo("""danger()""")}"""',
    'rf"{mapping["key"]}"',
])
def test_f_string_nested_quotes(literal):
    assert_masked("code.py", literal)


@pytest.mark.parametrize("ext", ["jsx", "tsx"])
def test_jsx_text_and_nested_expressions(ext):
    source = """const el = <><a title="can't" onClick={() => keep(1)}>don't
    <b>{items.map(x => <i>{keep(x)} "round()"</i>)}</b></a>https://host/round()</>;
    const smaller = x<y && keep(2); const value = keep<number>(1);"""
    code = strip_comments_and_strings(source, f"code.{ext}")
    assert "round" not in code and "can't" not in code
    assert len(source) == len(code)
    assert [m.start() for m in re.finditer("keep", source)] == [m.start() for m in re.finditer("keep", code)]


@pytest.mark.parametrize(("path", "literal"), [
    ("code.kt", '"""C:\\"""'),
    ("code.cs", '""""aa"""round()""""'),
    ("code.cpp", "// continued\\\r\nround()\\\rround()"),
    ("code.rs", "'('"),
])
def test_literal_and_comment_terminators(path, literal):
    assert_masked(path, literal)


@pytest.mark.parametrize("ext", ["swift", "kt", "kts"])
def test_escaped_identifier_keeps_name_and_offsets(ext):
    assert strip_comments_and_strings("f.`keep`(x)", f"code.{ext}") == "f. keep (x)"


def test_cpp_digit_separator_does_not_hide_character_literals():
    code = "int n = 0xcafe'AB'cd; char c = u'a'; keep();"
    assert strip_comments_and_strings(code, "code.cpp") == code.replace("'a'", "   ")


@pytest.mark.parametrize(("path", "literal"), [
    ("code.rb", r"%q{nested {x} \} don't}"),
    ("code.rb", r"%q!don't \! stop!"),
    ("code.bash", r"$'it\'s'"),
    ("code.php", "<<<'TEXT'\r\nTEXTmore\r\nround()\r\nTEXT"),
])
def test_delimited_string_contents(path, literal):
    assert_masked(path, literal)


def test_php_only_enters_html_outside_literals_and_block_comments():
    text = """<p>round()</p><?php echo "?>"; /* ?> */ keep(); # ?>round()<?= keep() ?>"""
    code = strip_comments_and_strings(text, "code.php")
    assert "round" not in code and code.count("keep") == 2


def test_shell_comment_requires_a_word_boundary():
    text = "echo x/#; echo \\#; echo $#; # skip\n#skip\nkeep"
    assert strip_comments_and_strings(text, "code.sh") == text.replace("# skip", "      ").replace("#skip", "     ")


def test_java_unicode_line_terminators_require_an_eligible_backslash():
    source = r"// \\u000a skip() \uu000D keep()"
    assert strip_comments_and_strings(source, "code.java") == " " * source.index("keep") + "keep()"


@pytest.mark.parametrize(("path", "literal"), [
    ("code.dart", "r'c:\\'"),
    ("code.sql", r"e'it\'s'"),
    ("code.sql", r"E'one''two\'three'"),
    ("code.sql", "'c:\\'"),
])
def test_quote_escape_mode_depends_on_prefix(path, literal):
    assert_masked(path, literal)


@pytest.mark.parametrize(("path", "literal"), [
    ("code.cs", '$"{{escaped}} {Foo("don\'t")} {new C { Value = "round()" }}"'),
    ("code.sh", "<<-END\r\n END\r\nround()\r\n\tEND"),
    ("code.rb", "<<~TEXT\n  round()\n  TEXT"),
    ("code.ps1", '@"\r\n"round()\r\n  "@\r\nround()\r\n"@'),
    ("code.zig", "\\\\round() // text"),
])
def test_multiline_delimiters_and_interpolation(path, literal):
    assert_masked(path, literal)


@pytest.mark.parametrize(("path", "text"), [
    ("code.sh", "cat <<'END-DOC' | keep\ndanger\nEND-DOC\nkeep"),
    ("code.rb", "x = <<~TEXT.keep\n  danger()\n TEXT\nkeep()"),
    ("code.yml", "key: >- # comment\r\n  danger()\r\n\r\n  danger()\r\nnext: keep()"),
    ("code.yaml", "list:\n  - note: |2+\n      danger()\n    next: keep()"),
    ("code.zig", "const x =\n  \\\\danger()\n  \\\\don't\n;\nkeep()"),
])
def test_document_body_stops_before_following_code(path, text):
    code = strip_comments_and_strings(text, path)
    assert "danger" not in code and len(text) == len(code)
    assert [m.start() for m in re.finditer("keep", text)] == [m.start() for m in re.finditer("keep", code)]
