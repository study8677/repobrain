"""Shared user-facing refresh outcomes for CLI and tool entry points."""
from __future__ import annotations

from repobrain_engine.hub.contracts import RefreshStatus

from ._utils import redact_secrets


def format_refresh_result(status: RefreshStatus) -> str:
    """Describe the actual outcome without claiming incomplete work was published."""
    if status.overall_status == "success":
        if status.mode == "noop":
            return "Knowledge base is already up to date; no update needed."
        if status.resumed:
            action = "Continuation of the previous refresh"
        else:
            action = "Full build" if status.mode == "full" else "Incremental update"
        summary = f"Knowledge base updated: {action} completed."
        metrics: list[str] = []
        if status.duration_seconds > 0:
            metrics.append(f"{status.duration_seconds:.1f}s")
        if status.token_usage.total_tokens > 0:
            metrics.append(
                f"{status.token_usage.total_tokens:,} tokens "
                f"(in={status.token_usage.input_tokens:,}, out={status.token_usage.output_tokens:,})"
            )
        if status.token_usage.unmetered_attempts:
            metrics.append(f"token usage unavailable for {status.token_usage.unmetered_attempts} attempt(s)")
        if metrics:
            return f"{summary} ({', '.join(metrics)})"
        return summary

    if status.overall_status == "unresolved":
        message = "Knowledge base was not changed: incremental impact remains unresolved."
    elif status.overall_status == "partial":
        message = "Knowledge-base refresh is incomplete; active generation was preserved."
    else:
        message = "Knowledge-base refresh failed; active generation was preserved."
    details = [f"{failure.stage}: {redact_secrets(failure.reason)}" for failure in status.failures]
    if status.impact_plan_path:
        details.append(f"Plan: {redact_secrets(status.impact_plan_path)}")
    details.append("Run `rb-refresh` to retry or continue.")
    return "\n".join([message, *details])
