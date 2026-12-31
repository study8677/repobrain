"""Regression cases for executable matchers and prose-only recurrences."""

import json
import os
import re

import pytest
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub._guardrail_matchers import (
    Source,
    match_call_universal,
    match_regex,
)
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


def rules(root, *specs):
    atomic_write_json(root / ".repobrain/guardrails.json", {"schema_version": 2, "guardrails": list(specs)})


def test_strict_scan_reports_unreadable_subdirectory(tmp_path, monkeypatch):
    rules(tmp_path, {"id": "ban", "forbidden_calls": ["danger"], "scope_glob": ["*.py"]})
    atomic_write_text(tmp_path / "ok.py", "pass\n")
    atomic_write_text(tmp_path / "lib/pay.py", "danger()\n")
    scandir = os.scandir

    def deny_lib(path):
        if os.fspath(path) == str(tmp_path / "lib"):
            raise PermissionError(13, "Permission denied", path)
        return scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", deny_lib)
        report = lk.check_guardrails(tmp_path, require_rules=True)
    assert (report["status"], report["exit_code"], report["passed"]) == ("coverage_gap", 2, False)
    assert any("lib" in warning and "Permission denied" in warning for warning in report["warnings"])
    coverage, = report["rule_coverage"]
    assert coverage["status"] == "evaluation_error" and coverage["evaluated_files_count"] == 1
    assert any("lib" in reason for reason in coverage["skip_reasons"])
    violation, = lk.check_guardrails(tmp_path, require_rules=True)["violations"]
    assert (violation["file"], violation["line"]) == ("lib/pay.py", 1)


def test_explicit_target_preserves_leading_space(tmp_path):
    rules(tmp_path, {"id": "ban", "forbidden_calls": ["danger"]})
    atomic_write_text(tmp_path / " pay.py", "danger()\n")
    atomic_write_text(tmp_path / "pay.py", "pass\n")
    for target in (" pay.py", "./ pay.py"):
        report = lk.check_guardrails(tmp_path, target_paths=[target], require_rules=True)
        assert (report["status"], report["exit_code"], report["checked_files"]) == ("FAIL", 1, 1)
        violation, = report["violations"]
        assert (violation["file"], violation["line"]) == (" pay.py", 1)


def test_generated_guardrail_id_cannot_replace_manual_rule(tmp_path):
    rules(tmp_path, {"id": "guardrail-pay", "forbidden_calls": ["danger"]})
    atomic_write_text(tmp_path / "pay.py", "danger()\n")
    path = tmp_path / ".repobrain/guardrails.json"
    original = path.read_bytes()
    with pytest.raises(lk.LivingKnowledgeError, match="guardrail-pay"):
        lk.record_pitfall(tmp_path, pitfall_id="pay", title="Pay", symptom="Wrong amount",
                          prevention_rule="Avoid other()", forbidden_calls=["other"])
    assert path.read_bytes() == original
    assert not lk.load_pitfalls(tmp_path)
    report = lk.check_guardrails(tmp_path, require_rules=True)
    assert report["status"] == "FAIL"
    assert [v["guardrail_id"] for v in report["violations"]] == ["guardrail-pay"]


def test_ast_calls_and_aliases_are_scoped_and_report_call_lines(tmp_path):
    rules(tmp_path, {"id": "money", "matcher": {"type": "ast_call", "forbidden_calls": ["round", "datetime.now"]}})
    atomic_write_text(tmp_path / "app.py", '''"""Never call round() or datetime.now()"""
# round(x)
warning = "datetime.datetime.now()"
round (x)
builtins.round(x)
nearest = round
nearest(x)
from builtins import round as r
r(x)
import datetime as dt
dt.datetime.now()
datetime.datetime.now()
from datetime import datetime as clock
clock.now()
def refund(x):
    local = nearest
    local(x)
    local = safe
    local(x)
def unrelated(local, nearest):
    local(x)
    nearest(x)
nearest = safe
nearest(x)
''')
    atomic_write_text(tmp_path / "notes.txt", "round(x)")
    report = lk.check_guardrails(tmp_path)
    assert report["checked_files"] == 2 and report["checked_guardrails"] == 1
    python_hits, text_hit = report["violations"][:-1], report["violations"][-1]
    assert [v["line"] for v in python_hits] == [4, 5, 7, 9, 11, 12, 14, 17]
    assert all(v["actual_backend"] == "python_ast" for v in python_hits)
    assert text_hit["file"] == "notes.txt" and text_hit["actual_backend"] == "universal_lexer"
    assert all(v["matcher"] == "ast_call" for v in report["violations"])
    assert lk.diagnose_living_knowledge(tmp_path)["status"] == "ok"


@pytest.mark.parametrize("expression", [
    "[f for f in (str,)]",
    "[f(1) for f in (str,)]",
    "{f(1) for f in (str,) if f(2)}",
    "{f(1): f(2) for f, _ in [(str, 0)]}",
    "(f(1) for f in (str,) for x in f(2) if f(x))",
    "[[f(1) for f in (str,)] for _ in (0,)]",
    "[f(1) for _ in (0,) for f in (str,) if f(2)]",
])
def test_comprehension_targets_shadow_only_inside_the_expression(expression):
    source = Source("app.py", f"from builtins import round as f\n{expression}\nvalue = f(1.5)")
    assert source.call_lines(["round"]) == {3}
    assert [hit["line"] for hit in source.match_call_universal("round")] == [3]


@pytest.mark.parametrize(("code", "expected"), [
    pytest.param(
        "from builtins import round as f\n[f(1) for f in\n (str,) * f(1.5) if f(2)]",
        {3}, id="outer-iterable-before-target",
    ),
    pytest.param(
        "from builtins import round as f\nclass C:\n    f = str\n"
        "    def run(self): return f(1.5)\nx = C().run()",
        {4}, id="method-skips-class",
    ),
    pytest.param(
        "class C:\n    from builtins import round as f\n"
        "    def run(self, x=f(1.5)):\n        return f(x)\nf = str",
        {3}, id="class-alias-only-in-default",
    ),
    pytest.param(
        "def outer():\n    from builtins import round as f\n    class C:\n"
        "        f = str\n        def method(self):\n"
        "            def nested(): return f(1.5)\n            return nested()",
        {6}, id="method-closes-over-function",
    ),
    pytest.param(
        "from builtins import round as f\nclass C:\n    f = lambda n: (n,)\n"
        "    a = f(1)\n    b = [f(x) for x in\n         f(2)]\n    c = lambda: f(1.5)",
        {5, 7}, id="class-comprehension-and-lambda",
    ),
    pytest.param(
        "def calc(): return r(2.5)\nfrom builtins import round as r\nx = calc()",
        {1}, id="late-from-import",
    ),
    pytest.param(
        "def outer():\n    async def nested(): return b.round(1.5)\n"
        "    return nested\nimport builtins as b",
        {2}, id="late-module-import-in-nested-function",
    ),
    pytest.param(
        "class C:\n    r = str\n    def method(self): return r(1.5)\n"
        "from builtins import round as r",
        {3}, id="late-import-in-method",
    ),
    pytest.param(
        "r = str\nx = r(1)\ndef calc(x=r(2)):\n    return r(3)\n"
        "from builtins import round as r\nx = calc()",
        {4}, id="late-import-only-in-body",
    ),
    pytest.param(
        "def first(r): return r(1.5)\ndef second():\n    r = str\n    return r(1.5)\n"
        "from builtins import round as r",
        set(), id="locals-shadow-late-import",
    ),
    pytest.param(
        "calc = lambda: r(1.5)\nif enabled:\n    from builtins import round as r",
        {1}, id="late-import-in-module-control-flow",
    ),
    pytest.param(
        "r = str\ndef calc(): return r(1.5)\n"
        "def other():\n    from builtins import round as r",
        set(), id="local-import-is-not-global",
    ),
    pytest.param(
        "from builtins import round as r\nr = str\ndef calc(): return r(1.5)",
        set(), id="rebound-before-definition",
    ),
    pytest.param(
        "from builtins import round as f\nx: f(1.5)",
        {2}, id="bare-annotation",
    ),
    pytest.param(
        "from builtins import round as f\nf: f(1.5)\ny: f(2.5) = 0\nf(3.5)",
        {2, 3, 4}, id="annotation-without-value-does-not-rebind",
    ),
])
def test_python_alias_scope_invariants(code, expected):
    source = Source("app.py", code)
    assert source.call_lines(["builtins.round"]) == expected
    assert [hit["line"] for hit in source.match_call_universal("builtins.round")] == sorted(expected)


def test_derived_calls_ignore_comments_literals_and_preferred_replacement(tmp_path):
    report = {"title": "Time", "symptom": "Local timestamps",
                  "prevention_rule": "Never call `datetime.now()` or `round()`. Use `utc_now()` instead."}
    lk.record_pitfall(tmp_path, **report)
    result = lk.record_pitfall(tmp_path, **report)
    assert result["guardrail"]["matcher"] == "ast_call"
    assert result["guardrail"]["forbidden_calls"] == ["datetime.now", "round"]
    path = tmp_path / "clock.py"
    atomic_write_text(path, '"""round()"""\n# Never call round()\nwarn = "round()"\nutc_now()\n')
    assert lk.check_guardrails(tmp_path)["status"] == "PASS"
    atomic_write_text(path, "import datetime as dt\nnow = dt.datetime.now\nnow()\nnearest = round; nearest(x)\n")
    assert [v["line"] for v in lk.check_guardrails(tmp_path)["violations"]] == [3, 4]


@pytest.mark.parametrize("ext", ["js", "tsx", "ts", "go", "py"])
def test_code_only_and_opt_in_comment_regex(tmp_path, ext):
    rules(tmp_path, {"id": "legacy", "forbidden_regex": r"round\("},
          {"id": "all", "matcher": {"type": "regex", "pattern": r"round\(", "match_comments": True}})
    if ext == "py":
        text = '# round(x)\nurl = "#" # round(x)\nround(x) # comment\n'
    else:
        text = '// round(x)\nurl = "https://a"; /* round(x)\nround(x) */ round(x) // comment\n'
    atomic_write_text(tmp_path / f"app.{ext}", text)
    result = lk.check_guardrails(tmp_path)
    assert [(v["guardrail_id"], v["line"]) for v in result["violations"]] == [
        ("all", 1), ("all", 2), ("all", 3), ("legacy", 3),
    ]


def test_prose_stays_advisory_until_a_matcher_is_supplied(tmp_path):
    report = {"title": "Half cent", "symptom": "Refund off by one", "prevention_rule": "Never round refunds.",
                  "scope_glob": ["*.py"]}
    assert lk.record_pitfall(tmp_path, **report)["status"] == "active"
    for count in (2, 3):
        item = lk.record_pitfall(tmp_path, **report)
        assert item["recurrence_count"] == count
        assert item["status"] == "advisory_reminder" and item["guardrail"] is None
        assert not item["promotion_eligible"] and not item["was_graduated"]
        assert "no automated enforcement" in item["warnings"][0]
        assert lk.load_guardrails(tmp_path) == []
        assert not lk.query_living_knowledge(tmp_path)["guardrails"]
    diagnostic = lk.diagnose_living_knowledge(tmp_path)
    assert diagnostic["freshness"]["advisory_reminder"] == 1
    assert diagnostic["freshness"]["graduated"] == 0
    promoted = lk.record_pitfall(tmp_path, **report, forbidden_regex=r"round\(")
    assert promoted["recording"]["escalated"] and promoted["guardrail"]["matcher"] == "regex"
    assert not promoted["warnings"]


def test_legacy_null_graduation_is_never_enforced(tmp_path):
    report = {"title": "Rounding", "symptom": "Wrong refund", "prevention_rule": "Avoid rounding errors"}
    first = lk.record_pitfall(tmp_path, **report)
    path = tmp_path / ".repobrain/pitfalls.jsonl"
    record = json.loads(path.read_text(encoding="utf-8"))
    spec = {"id": "null-rule", "pitfall_id": first["id"], "forbidden_regex": None, "source": "derived"}
    record.update(status="graduated_to_guardrail", recurrence_count=2, guardrail=spec)
    atomic_write_text(path, json.dumps(record))
    rules(tmp_path, spec)
    assert lk.load_pitfalls(tmp_path)[0]["status"] == "advisory_reminder"
    result = lk.check_guardrails(tmp_path, require_rules=True)
    assert result["status"] == "no_executable_guardrails" and result["exit_code"] == 2
    assert "no automated enforcement" in str(result["warnings"])
    assert lk.diagnose_living_knowledge(tmp_path)["status"] == "warning"
    assert not lk.query_living_knowledge(tmp_path)["guardrails"]


@pytest.mark.parametrize("rule", [
    {"matcher": "ast_call", "forbidden_calls": []},
    {"matcher": "ast_call", "forbidden_calls": ["round()"]},
    {"matcher": "regex", "match_comments": "false", "forbidden_regex": "bad"},
    {"matcher": "command", "command": []},
    {"matcher": "unknown"},
])
def test_invalid_matcher_is_an_error(tmp_path, rule):
    rules(tmp_path, {"id": "bad", **rule})
    with pytest.raises(lk.LivingKnowledgeError, match="invalid guardrail"):
        lk.check_guardrails(tmp_path)


def test_invalid_python_cannot_pass_an_ast_rule(tmp_path):
    rules(tmp_path, {"id": "money", "matcher": "ast_call", "forbidden_calls": ["round"]})
    atomic_write_text(tmp_path / "bad.py", "round(\n")
    with pytest.raises(lk.LivingKnowledgeError, match="Cannot analyze bad.py"):
        lk.check_guardrails(tmp_path)


def test_shell_command_runs_once_without_source_files(tmp_path):
    rules(tmp_path, {"id": "tests", "matcher": {"type": "command", "command": "exit 0"}})
    result = lk.check_guardrails(tmp_path, run_commands=True)
    assert result["status"] == "PASS" and result["checked_guardrails"] == 1
    assert result["checked_files"] == 0
    assert result["coverage_summary"]["total_evaluated_files"] == 0
    strict = lk.check_guardrails(tmp_path, run_commands=True, require_rules=True)
    assert strict["status"] == "uncovered_zero_files" and strict["exit_code"] == 2
    assert strict["rule_coverage"][0]["actual_backends_used"] == ["command"]


def test_previous_derived_literal_is_checked_as_a_python_call(tmp_path):
    report = {"title": "Rounding", "symptom": "Wrong refund", "prevention_rule": "Never call `round()`."}
    lk.record_pitfall(tmp_path, **report)
    lk.record_pitfall(tmp_path, **report)
    path = tmp_path / ".repobrain/pitfalls.jsonl"
    record = json.loads(path.read_text(encoding="utf-8"))
    spec = record["guardrail"]
    for field in ("matcher", "forbidden_calls", "command", "match_comments"):
        del spec[field]
    atomic_write_text(path, json.dumps(record))
    rules(tmp_path, spec)
    atomic_write_text(tmp_path / "app.py", '# round()\n"round()"\nnearest = round\nnearest(x)\n')
    result = lk.check_guardrails(tmp_path)
    assert [(v["line"], v["matcher"]) for v in result["violations"]] == [(4, "ast_call")]
    assert not result["warnings"]


def test_legacy_pitfall_call_prefix_checks_aliases_but_manual_regex_stays_literal(tmp_path):
    regex = r"\bround\s*\("
    item = lk.record_pitfall(tmp_path, title="Rounding", symptom="Wrong refund",
                             prevention_rule="Use cents.", forbidden_regex=regex)
    assert item["guardrail"]["matcher"] == "ast_call"
    path = tmp_path / ".repobrain/pitfalls.jsonl"
    record = json.loads(path.read_text(encoding="utf-8"))
    spec = record["guardrail"]
    del spec["matcher"], spec["forbidden_calls"]
    atomic_write_text(path, json.dumps(record))
    rules(tmp_path, spec, {"id": "literal", "matcher": "regex", "forbidden_regex": regex})
    atomic_write_text(tmp_path / "app.py", "# round()\nnearest = round; nearest(x)\n")
    violation, = lk.check_guardrails(tmp_path)["violations"]
    assert violation["matcher"] == "ast_call" and violation["line"] == 2


@pytest.mark.parametrize(("path", "trivia"), [
    ("code.py", '"""round()"""\n# round()'),
    ("code.js", "const apostrophe = /'/;"),
    ("code.ts", r"const pattern = /a\/[/]round(x)/gi;"),
    ("code.js", '`round() ${round()}`\n// round()'),
    ("code.ts", '/* round() */\n"round()"'),
    ("code.tsx", "<p title='round()'>{/* round() */}</p>"),
    ("code.go", "`round()\nround()`"),
    ("code.rs", 'r#"round("foo")"# // round()'),
    ("code.java", '"""round()\nround()"""'),
    ("code.cpp", 'R"tag(round("x"))tag" /* round() */'),
    ("code.cs", '@"round(""x"")" // round()'),
    ("code.rb", "'round()' # round()"),
    ("code.php", "<?php /* round() */ # round()"),
    ("code.sql", "'round()' -- round()"),
    ("code.sh", "echo 'round()' # round()"),
    ("code.lua", "--[[ round()\nround() ]]"),
    ("code.ps1", "<# round()\nround() #>"),
    ("code.asm", 'db "round()" ; round()'),
    ("code.html", '<!-- round() --><script>"round()"</script>'),
    ("code.vue", '<script setup lang="ts">/* round() */</script><style>/* round() */</style>'),
    ("code.xyz", '# round()\n// round()\n/* round() */ "round()"'),
])
def test_helpers_and_gate_ignore_trivia_and_find_multiline_calls(tmp_path, path, trivia):
    line = trivia.count("\n") + 2
    source = trivia + "\r\nMath.round\r\n(x)"
    hits = match_call_universal(source, path, "round")
    assert hits == [{"line": line, "column": 6, "actual_backend": "universal_lexer"}]
    pattern = r"\bround\s*\("
    assert match_regex(source, path, pattern) == [{"line": line, "column": 6, "actual_backend": "regex"}]
    raw = match_regex(source, path, pattern, strip_trivia=False)
    assert len(raw) == source.count("round")
    assert all(hit["actual_backend"] == "regex" for hit in raw)

    rules(tmp_path, {"id": "calls", "matcher": "ast_call", "forbidden_calls": ["round"]},
          {"id": "regex", "forbidden_regex": pattern})
    atomic_write_text(tmp_path / path, source, newline="")
    report = lk.check_guardrails(tmp_path, require_rules=True)
    assert report["coverage_summary"]["total_evaluated_files"] == 2
    assert [(v["line"], v["actual_backend"]) for v in report["violations"]] == [
        (line, "universal_lexer"), (line, "regex"),
    ]


@pytest.mark.parametrize(("path", "definition"), [
    ("code.py", "async def round(x): return x"),
    ("code.rb", "def self.round(x)\n  x\nend"),
    ("code.swift", "func round(_ x: Int) { }"),
    ("code.js", "export function /* name */ round(x) {}"),
    ("code.js", "function* round(x) {}"),
    ("code.ts", "class A { round(x: number): number { return x } }"),
    ("code.jsx", "const obj = { round(x) { return x; } };"),
    ("code.go", "func round(x int) int { return x }"),
    ("code.go", "func (m Math) round(x int) int { return x }"),
    ("code.rs", "pub fn round(x: i32) -> i32 { x }"),
    ("code.kt", "fun round(x: Int) = x"),
    ("code.java", "public static double round(double x) { return x; }"),
    ("code.cpp", "double round(double);"),
    ("code.cs", "public decimal round(decimal x) => x;"),
    ("code.php", "function &round($x) { return $x; }"),
    ("code.sql", "CREATE FUNCTION round(value int) RETURNS int"),
    ("code.xyz", "fn round(x)"),
])
def test_definitions_are_not_calls(path, definition):
    source = definition + "\nround(x)"
    hits = match_call_universal(source, path, "round")
    assert [hit["line"] for hit in hits] == [source.count("\n") + 1]


def test_qualified_symbols_boundaries_and_same_line_occurrences():
    source = (
        "surround(x); $round(x); roundUp(x); MathXround(x); OtherMath.round(x);\r"
        "Math /* comment */ . round(x); Math?.round?.(y); Math::round(z);\n"
        "if round(x) { return round(y); }"
    )
    hits = match_call_universal(source, "code.xyz", "Math.round")
    assert [hit["line"] for hit in hits] == [2, 2, 2]
    hits = match_call_universal(source, "code.xyz", "round")
    assert [hit["line"] for hit in hits] == [1, 2, 2, 2, 3, 3]
    assert all(hit["actual_backend"] == "universal_lexer" for hit in hits)


@pytest.mark.parametrize(("path", "code", "column"), [
    ("sample.swift", "let result = forbidden(items) { item in item.value }", 14),
    ("sample.rb", "forbidden(items) { |item| item.value }", 1),
])
def test_calls_with_trailing_closures_or_blocks(path, code, column):
    assert match_call_universal(code, path, "forbidden") == [
        {"line": 1, "column": column, "actual_backend": "universal_lexer"}
    ]


def test_qualified_call_before_a_block_is_not_a_method_definition():
    code = "if functions.round(x) { return true }"
    assert match_call_universal(code, "code.go", "round") == [
        {"line": 1, "column": 14, "actual_backend": "universal_lexer"}
    ]


def test_python_ast_enhances_calls_without_duplicate_lexical_hits():
    source = (
        "from builtins import round as r\n"
        "nearest = round; nearest(x)\n"
        "π = r(x); round(y)\n"
        "def scoped(nearest): return nearest(x)\n"
        "value = (builtins.round\n(x))\n"
        "round\n(x)\n"
    )
    assert match_call_universal(source, "code.PY", "round") == [
        {"line": 2, "column": 18, "actual_backend": "python_ast"},
        {"line": 3, "column": 5, "actual_backend": "python_ast"},
        {"line": 3, "column": 11, "actual_backend": "python_ast"},
        {"line": 5, "column": 10, "actual_backend": "python_ast"},
        {"line": 7, "column": 1, "actual_backend": "universal_lexer"},
    ]


def test_partial_python_and_non_python_do_not_claim_ast_results():
    source = "nearest = round; nearest(x)\nround("
    for path in ("code.py", "code.xyz"):
        assert match_call_universal(source, path, "round") == [
            {"line": 2, "column": 1, "actual_backend": "universal_lexer"}
        ]
    assert match_call_universal("nearest = round; nearest(x)", "code.xyz", "round") == []


def test_python_aliases_inside_templates_stay_masked():
    source = 'nearest = round\nlabel = f"{nearest(x)} {round(y)}"\nnearest(z)'
    assert match_call_universal(source, "code.py", "round") == [
        {"line": 3, "column": 1, "actual_backend": "python_ast"}
    ]


def test_regex_accepts_compiled_patterns_and_surfaces_invalid_rules():
    pattern = re.compile(r"round\(", re.IGNORECASE)
    assert match_regex("# ROUND()\nROUND()", "code.sh", pattern) == [
        {"line": 2, "column": 1, "actual_backend": "regex"}
    ]
    with pytest.raises(lk.timed_regex.error):
        match_regex("round()", "code.xyz", "[")
    with pytest.raises(ValueError):
        match_call_universal("round()", "code.xyz", "")


def test_source_code_lines_share_the_sanitizer_and_preserve_line_lengths():
    source = Source("code.xyz", b'"round()" /* round()\r\n*/round()\r\n')
    assert source.code_lines == [" " * len(source.lines[0]), "  round()"]
    assert source.lines == ['"round()" /* round()', "*/round()"]
