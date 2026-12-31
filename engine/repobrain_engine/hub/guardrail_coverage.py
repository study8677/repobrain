"""Per-rule coverage and gate policy, independent of the file scanner."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Literal, TypedDict

from ._utils import redact_secrets

CoverageStatus = Literal[
    "covered",
    "partial_coverage",
    "uncovered_zero_files",
    "unsupported_matcher",
    "evaluation_error",
]
GateStatus = Literal[
    "failed",
    "no_executable_guardrails",
    "coverage_gap",
    "uncovered_zero_files",
    "passed",
]


@dataclass(frozen=True)
class RuleCoverageRecord:
    """Count scope matches before backend selection. Record only backends actually run.

    Include paths in skip reasons when available, e.g. "app.ts: missing parser".
    An explicit matcher or evaluation failure takes precedence over file counts.
    """

    rule_id: str
    configured_matcher: str
    actual_backends_used: Collection[str] = field(default_factory=list)
    applicable_files_count: int = 0
    evaluated_files_count: int = 0
    skipped_files_count: int = 0
    skip_reasons: Sequence[str] = ()
    status: CoverageStatus = "covered"

    def __post_init__(self) -> None:
        applicable = self.applicable_files_count
        evaluated = self.evaluated_files_count
        if not 0 <= evaluated <= applicable or self.skipped_files_count < 0:
            raise ValueError(f"Invalid guardrail file counts for {self.rule_id}")
        # Snapshot scanner-owned collections and keep reports JSON serializable.
        backends = sorted(set(self.actual_backends_used))
        object.__setattr__(self, "actual_backends_used", backends)
        object.__setattr__(self, "skip_reasons", tuple(self.skip_reasons))
        if self.status in ("unsupported_matcher", "evaluation_error"):
            return
        if self.status not in ("covered", "partial_coverage", "uncovered_zero_files"):
            raise ValueError(f"Unknown guardrail coverage status: {self.status}")
        # A command result alone cannot certify any individual file, even
        # when the configured matcher and reported file counts suggest it did.
        file_backends = {name.strip() for name in backends} - {"command"}
        if evaluated and (not file_backends or "" in file_backends):
            object.__setattr__(self, "status", "evaluation_error")
        elif not evaluated:
            object.__setattr__(self, "status", "uncovered_zero_files")
        elif evaluated < applicable or self.skipped_files_count:
            object.__setattr__(self, "status", "partial_coverage")


@dataclass(frozen=True)
class CoverageSummary:
    """File totals count rule/file pairs, so overlapping scopes count separately."""

    total_active_rules: int
    covered_rules: int
    uncovered_rules: int
    partial_rules: int
    unsupported_rules: int
    total_applicable_files: int
    total_evaluated_files: int
    has_coverage_gaps: bool
    blocking_reason: str | None
    evaluation_error_rules: int = 0
    executed_commands: int = 0


def summarize_coverage(records: Sequence[RuleCoverageRecord]) -> CoverageSummary:
    """Summarize one record per active rule without pooling their coverage."""
    counts = Counter(record.status for record in records)
    gaps = [f"{r.rule_id} ({r.status})" for r in records if r.status != "covered"]
    return CoverageSummary(
        total_active_rules=len(records),
        covered_rules=counts["covered"],
        uncovered_rules=counts["uncovered_zero_files"],
        partial_rules=counts["partial_coverage"],
        unsupported_rules=counts["unsupported_matcher"],
        total_applicable_files=sum(r.applicable_files_count for r in records),
        total_evaluated_files=sum(r.evaluated_files_count for r in records),
        has_coverage_gaps=bool(gaps),
        blocking_reason="Guardrail coverage gap: " + ", ".join(gaps) if gaps else None,
        evaluation_error_rules=counts["evaluation_error"],
        executed_commands=sum(
            r.configured_matcher == "command" and r.actual_backends_used == ["command"]
            and r.status == "uncovered_zero_files" for r in records
        ),
    )


class GateOutcome(TypedDict):
    status: GateStatus
    passed: bool
    exit_code: int
    warnings: list[str]


def compute_guardrail_gate_outcome(
    violations: Collection[object],
    coverage_summary: CoverageSummary,
    require_rules: bool,
    strict_coverage: bool = True,
) -> GateOutcome:
    """Strict checks require per-file evidence, including for workspace commands."""
    summary = coverage_summary
    status: GateStatus
    warnings: list[str] = []
    if not summary.total_active_rules:
        status = "no_executable_guardrails"
        code = 2 if require_rules else 0
        warnings.append("No executable guardrails are active.")
    elif (
        not require_rules and not strict_coverage and summary.executed_commands
        and summary.executed_commands + summary.covered_rules == summary.total_active_rules
    ):
        # A trusted workspace command has a process result, but no per-file receipt.
        status, code = "passed", 0
        warnings.append("Workspace commands ran without per-file coverage evidence.")
    elif (
        not summary.total_applicable_files
        and not summary.unsupported_rules
        and not summary.evaluation_error_rules
        and not summary.partial_rules
    ):
        status = "uncovered_zero_files"
        code = 2 if require_rules or strict_coverage else 0
        warnings.append(
            "Zero coverage: no files matched any active guardrail in the scanned targets."
        )
    elif (
        summary.has_coverage_gaps
        or summary.covered_rules != summary.total_active_rules
        or summary.total_evaluated_files < summary.total_active_rules
        or summary.total_evaluated_files != summary.total_applicable_files
        or summary.unsupported_rules
        or summary.evaluation_error_rules
        or summary.partial_rules
        or summary.uncovered_rules
        or summary.blocking_reason
    ):
        status = "coverage_gap"
        code = 2
        warnings.append(
            summary.blocking_reason
            or "Incomplete guardrail coverage. Check skipped files and backends."
        )
    else:
        status = "passed"
        code = 0

    if violations:
        status, code = "failed", 1
    return {
        "status": status,
        "passed": status == "passed",
        "exit_code": code,
        "warnings": warnings,
    }


def format_coverage_report(
    coverage_summary: CoverageSummary, records: Sequence[RuleCoverageRecord]
) -> str:
    """Render the configured matcher separately from observed evaluation backends."""
    summary = coverage_summary
    lines = [
        (
            f"Guardrail coverage: {summary.covered_rules}/{summary.total_active_rules} active rules covered, "
            f"{summary.total_evaluated_files}/{summary.total_applicable_files} rule/file pairs evaluated."
        ),
        (
            f"Uncovered: {summary.uncovered_rules}, partial: {summary.partial_rules}, "
            f"unsupported: {summary.unsupported_rules}, evaluation errors: {summary.evaluation_error_rules}."
        ),
    ]
    if not summary.total_active_rules:
        lines.append("No executable guardrails are active.")
    for record in records:
        backends = ", ".join(record.actual_backends_used) or "none"
        lines.append(
            f"- {record.rule_id} [{record.status}] configured matcher: {record.configured_matcher}, "
            f"actual backend(s): {backends}, evaluated: {record.evaluated_files_count}/"
            f"{record.applicable_files_count}, skipped: {record.skipped_files_count}"
        )
        if record.configured_matcher == "command" and record.actual_backends_used:
            lines.append("  Workspace command ran without per-file coverage evidence.")
        elif not record.applicable_files_count and not record.skip_reasons:
            lines.append("  No matching files in the scanned targets.")
        for reason in record.skip_reasons:
            lines.append(f"  {reason}")
    return redact_secrets("\n".join(lines))
