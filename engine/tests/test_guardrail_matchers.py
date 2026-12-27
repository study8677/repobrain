"""Regression cases for executable matchers and prose-only recurrences."""

import json

import pytest
from repobrain_engine.hub import living_knowledge as lk
from repobrain_engine.hub.storage import atomic_write_json, atomic_write_text


def rules(root, *specs):
    atomic_write_json(root / ".repobrain/guardrails.json", {"schema_version": 2, "guardrails": list(specs)})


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
    assert report["checked_files"] == report["checked_guardrails"] == 1
    assert [v["line"] for v in report["violations"]] == [4, 5, 7, 9, 11, 12, 14, 17]
    assert all(v["matcher"] == "ast_call" for v in report["violations"])
    assert lk.diagnose_living_knowledge(tmp_path)["status"] == "ok"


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
    assert result["status"] == "no_executable_guardrails" and result["exit_code"] == 1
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
