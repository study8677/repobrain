"""Coverage must be demonstrated separately for every active guardrail."""

from dataclasses import replace

import pytest
from repobrain_engine.hub.guardrail_coverage import (
    RuleCoverageRecord,
    compute_guardrail_gate_outcome,
    format_coverage_report,
    summarize_coverage,
)

WORKING = RuleCoverageRecord("working", "regex", {"regex"}, 6, 6)
NON_PYTHON = ("app.js", "view.tsx", "lib.rs", "main.go", "App.java", "app.rb")


@pytest.mark.parametrize("require_rules", [False, True])
@pytest.mark.parametrize("strict", [False, True])
def test_six_non_python_files_cannot_pass_without_evaluation(require_rules, strict):
    rule = RuleCoverageRecord(
        "no-round",
        "ast_call",
        applicable_files_count=len(NON_PYTHON),
        skipped_files_count=len(NON_PYTHON),
        skip_reasons=[f"{path}: no available backend" for path in NON_PYTHON],
    )
    summary = summarize_coverage([rule])
    assert summary.total_active_rules == summary.uncovered_rules == 1
    assert summary.total_applicable_files == 6
    assert summary.total_evaluated_files == summary.covered_rules == 0
    outcome = compute_guardrail_gate_outcome([], summary, require_rules, strict)
    assert outcome["status"] == "coverage_gap" and outcome["exit_code"] == 2
    assert not outcome["passed"] and "no-round" in outcome["warnings"][0]
    report = format_coverage_report(summary, [rule])
    assert "actual backend(s): none" in report and "skipped: 6" in report
    for path in NON_PYTHON:
        assert path in report


@pytest.mark.parametrize(
    "other",
    [
        RuleCoverageRecord("broken", "ast_call"),
        RuleCoverageRecord("broken", "ast_call", applicable_files_count=6),
        RuleCoverageRecord("broken", "ast_call", status="unsupported_matcher"),
        RuleCoverageRecord("broken", "ast_call", status="evaluation_error"),
        RuleCoverageRecord(
            "broken", "ast_call", {"ast_call"}, 6, 5, 1, ["lib.py: oversized"]
        ),
        RuleCoverageRecord(
            "broken", "ast_call", {"ast_call"}, 6, 6, status="evaluation_error"
        ),
    ],
)
def test_one_working_rule_never_masks_another(other):
    summary = summarize_coverage([WORKING, other])
    assert summary.has_coverage_gaps
    assert summary.total_active_rules == 2 and summary.covered_rules == 1
    assert (
        "broken" in summary.blocking_reason and "working" not in summary.blocking_reason
    )
    outcome = compute_guardrail_gate_outcome([], summary, require_rules=False)
    assert (outcome["status"], outcome["exit_code"], outcome["passed"]) == (
        "coverage_gap",
        2,
        False,
    )
    assert "broken" in outcome["warnings"][0]


@pytest.mark.parametrize("failure", ["unsupported_matcher", "evaluation_error"])
def test_failure_precedes_unmatched_scope(failure):
    rule = RuleCoverageRecord("missing", "ast_call", status=failure)
    summary = summarize_coverage([rule])
    assert summary.unsupported_rules == int(failure == "unsupported_matcher")
    assert summary.evaluation_error_rules == int(failure == "evaluation_error")
    result = compute_guardrail_gate_outcome([], summary, True, strict_coverage=False)
    assert result["status"] == "coverage_gap" and result["exit_code"] == 2
    assert failure in result["warnings"][0]


def test_violation_wins_even_with_coverage_gaps():
    summary = summarize_coverage([WORKING, RuleCoverageRecord("missing", "ast_call")])
    result = compute_guardrail_gate_outcome(
        [{"guardrail_id": "working"}], summary, True
    )
    assert result["status"] == "failed" and result["exit_code"] == 1
    assert not result["passed"] and "missing" in result["warnings"][0]


@pytest.mark.parametrize("require_rules,code", [(True, 2), (False, 0)])
def test_empty_rule_set_never_reports_passed(require_rules, code):
    summary = summarize_coverage([])
    result = compute_guardrail_gate_outcome([], summary, require_rules)
    assert (
        result["status"] == "no_executable_guardrails" and result["exit_code"] == code
    )
    assert not result["passed"] and result["warnings"]
    assert "No executable guardrails" in format_coverage_report(summary, [])


@pytest.mark.parametrize("require_rules,strict,code", [
    (True, True, 2), (True, False, 2), (False, True, 2), (False, False, 0),
])
def test_entirely_unmatched_scope_is_explicit(require_rules, strict, code):
    records = [
        RuleCoverageRecord("one", "ast_call"),
        RuleCoverageRecord("two", "regex"),
    ]
    summary = summarize_coverage(records)
    result = compute_guardrail_gate_outcome([], summary, require_rules, strict)
    assert result["status"] == "uncovered_zero_files" and result["exit_code"] == code
    assert not result["passed"] and "no files matched" in result["warnings"][0]
    assert format_coverage_report(summary, records).count("No matching files") == 2


def test_actual_backend_and_overlapping_rule_scopes():
    fallback = replace(WORKING, rule_id="fallback", configured_matcher="ast_call")
    mixed = replace(
        fallback, rule_id="mixed", actual_backends_used=["regex", "ast_call", "regex"]
    )
    summary = summarize_coverage([fallback, mixed])
    assert summary.total_active_rules == summary.covered_rules == 2
    assert summary.total_applicable_files == summary.total_evaluated_files == 12
    assert not summary.has_coverage_gaps and summary.blocking_reason is None
    assert compute_guardrail_gate_outcome([], summary, True) == {
        "status": "passed",
        "passed": True,
        "exit_code": 0,
        "warnings": [],
    }
    report = format_coverage_report(summary, [fallback, mixed])
    line = next(line for line in report.splitlines() if "fallback" in line)
    assert "configured matcher: ast_call, actual backend(s): regex," in line
    assert "actual backend(s): ast_call" not in line
    assert "actual backend(s): ast_call, regex," in report


def test_missing_backend_cannot_claim_coverage():
    rule = replace(WORKING, actual_backends_used=set())
    assert rule.status == "evaluation_error"
    result = compute_guardrail_gate_outcome([], summarize_coverage([rule]), True)
    assert result["exit_code"] == 2 and result["status"] == "coverage_gap"


@pytest.mark.parametrize("matcher", ["command", "ast_call", "regex"])
@pytest.mark.parametrize("backends,valid", [
    ([], False), (["command"], False), (["command", "command"], False),
    (["python_ast"], True), (["command", "regex"], True),
])
@pytest.mark.parametrize("other_rules", [[], [WORKING]], ids=["alone", "with-covered-rule"])
def test_strict_gate_requires_file_evidence_for_each_rule(matcher, backends, valid, other_rules):
    record = RuleCoverageRecord("claim", matcher, backends, 1, 1)
    summary = summarize_coverage([*other_rules, record])
    outcome = compute_guardrail_gate_outcome([], summary, require_rules=True)
    assert outcome["passed"] is valid
    assert outcome["exit_code"] == (0 if valid else 2)
    if not valid:
        assert outcome["status"] == "coverage_gap"
        assert "claim" in summary.blocking_reason


def test_zero_file_command_result_is_only_sufficient_for_an_opt_in_non_strict_check():
    command = RuleCoverageRecord("build", "command", ["command"])
    summary = summarize_coverage([WORKING, command])
    assert summary.executed_commands == 1
    for require_rules, strict in [(True, True), (True, False), (False, True), (False, False)]:
        outcome = compute_guardrail_gate_outcome([], summary, require_rules, strict)
        assert outcome["exit_code"] == (2 if require_rules or strict else 0)


def test_partial_coverage_redacts_skip_details(monkeypatch):
    monkeypatch.setenv("EXAMPLE_API_KEY", "example-secret-token")
    rule = replace(
        WORKING,
        evaluated_files_count=5,
        skipped_files_count=1,
        skip_reasons=["main.go: read failed example-secret-token"],
    )
    summary = summarize_coverage([rule])
    assert summary.partial_rules == 1 and summary.has_coverage_gaps
    report = format_coverage_report(summary, [rule])
    assert "main.go: read failed" in report and "example-secret-token" not in report
    assert "partial_coverage" in report and "evaluated: 5/6" in report


@pytest.mark.parametrize(
    "applicable,evaluated,skipped", [(-1, 0, 0), (2, 3, 0), (2, -1, 0), (2, 1, -1)]
)
def test_invalid_counts_are_rejected(applicable, evaluated, skipped):
    with pytest.raises(ValueError, match="file counts"):
        RuleCoverageRecord("bad", "regex", {"regex"}, applicable, evaluated, skipped)
