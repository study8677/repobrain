"""Shared model execution, concurrency bounds and output checks for refresh."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from ._utils import api_concurrency, concurrency_limit, redact_secrets
from .contracts import RefreshStatus
from .refresh_state import _record_stage_usage


def _get_retry_config(
    max_retries: int | None = None,
    base_delay: float | None = None,
) -> tuple[int, float]:
    """Read retry configuration from environment variables."""
    if max_retries is None:
        try:
            max_retries = max(0, int(os.environ.get("RB_REFRESH_RETRY_COUNT", "3")))
        except (ValueError, TypeError):
            max_retries = 3
    if base_delay is None:
        try:
            base_delay = max(0.0, float(os.environ.get("RB_REFRESH_RETRY_DELAY", "1.0")))
        except (ValueError, TypeError):
            base_delay = 1.0
    return max_retries, base_delay


def _is_retryable_error(exc: Exception) -> bool:
    """Check if an exception qualifies for retry during refresh.

    Delegates to the shared classifier in ``_providers`` with bare local
    ``asyncio.wait_for`` timeouts marked non-retryable so slow/stalling model
    attempts fail promptly instead of multiplying wall-clock latency.
    """
    from repobrain_engine.hub._providers import is_retryable_provider_error

    return is_retryable_provider_error(exc, retry_bare_timeout=False)


# Overhead allowed on top of one host-runner call when the outer per-group
# module budget is derived from it: process start, prompt assembly and parsing.
MODULE_TIMEOUT_OVERHEAD_SECONDS = 60.0

# Matches the RB_HOST_TIMEOUT_SECONDS default in config.py.
DEFAULT_HOST_TIMEOUT_SECONDS = 600.0


def module_agent_timeout() -> float:
    """Outer per-group budget for module agents, in seconds.

    An explicit RB_MODULE_AGENT_TIMEOUT_SECONDS always wins. Otherwise the
    budget is the host runner's own timeout plus a small overhead, so a group
    that legitimately uses the whole host call is not cut off by the outer
    limit (#138).
    """
    explicit = os.environ.get("RB_MODULE_AGENT_TIMEOUT_SECONDS", "").strip()
    if explicit:
        return float(explicit)
    raw_host = os.environ.get("RB_HOST_TIMEOUT_SECONDS", "").strip()
    try:
        host = float(raw_host) if raw_host else DEFAULT_HOST_TIMEOUT_SECONDS
    except ValueError:
        host = DEFAULT_HOST_TIMEOUT_SECONDS
    if host <= 0:
        host = DEFAULT_HOST_TIMEOUT_SECONDS
    return host + MODULE_TIMEOUT_OVERHEAD_SECONDS


async def _run_with_retry(
    coro_fn,
    *args,
    max_retries: int | None = None,
    base_delay: float | None = None,
    timeout: float | None = None,
    context: str = "",
    status: RefreshStatus | None = None,
    stage: str = "",
    **kwargs,
):
    """Run an async coroutine with retry and exponential backoff."""
    max_retries, base_delay = _get_retry_config(max_retries, base_delay)
    for attempt in range(max_retries + 1):
        result = None
        try:
            if timeout is not None and timeout > 0:
                result = await asyncio.wait_for(coro_fn(*args, **kwargs), timeout=timeout)
            else:
                result = await coro_fn(*args, **kwargs)
            return result
        except Exception as exc:
            if attempt >= max_retries or not _is_retryable_error(exc):
                raise
            delay = base_delay * (2**attempt)
            label = f" ({redact_secrets(context)})" if context else ""
            raw_msg = redact_secrets(exc).replace("\n", " ").replace("\r", "")[:150]
            error_msg = raw_msg or type(exc).__name__
            print(
                f"  ⚠ Attempt {attempt + 1} failed{label}: {error_msg}. Retrying in {delay}s...",
                file=sys.stderr,
            )
            await asyncio.sleep(delay)
        finally:
            if status is not None:
                _record_stage_usage(status, stage, result)


async def _run_concurrently(*coros) -> None:
    """Run coroutines concurrently, cancelling and awaiting siblings on any error."""
    tasks = [asyncio.create_task(coro) for coro in coros]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def run_all_groups(jobs) -> None:
    """Allow independent groups to checkpoint before propagating an error."""
    outcomes = await asyncio.gather(*jobs, return_exceptions=True)
    for result in outcomes:
        if isinstance(result, BaseException):
            raise result


def group_concurrency() -> tuple[int, int]:
    """Validate both limits before issuing any model request."""
    return concurrency_limit("RB_REFRESH_CONCURRENCY", 8), api_concurrency()


def required_text(result: object, label: str) -> str:
    """Only actual non-blank text may become a knowledge artifact."""
    value = getattr(result, "final_output", None)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing or invalid {label} output.")
    return value.strip()


async def generate_group(
    workspace: Path,
    path: Path,
    *,
    module: str,
    group_name: str,
    group: object,
    agent: object,
    status: RefreshStatus,
    semaphore: asyncio.Semaphore,
) -> str:
    """Generate and durably write one group before callers checkpoint success."""
    from agents import Runner

    from .agents import create_agent
    from .group_facts import (
        facts_enabled,
        validate_group_document,
        write_group_document,
    )

    async with semaphore:
        result = await _run_with_retry(
            Runner.run,
            agent,
            "Analyze the supplied files and follow the required output format in your instructions.",
            max_turns=3,
            timeout=module_agent_timeout(),
            context=f"{module}/{group_name}",
            status=status,
            stage="module_docs",
        )
    content = required_text(result, "module knowledge")
    if facts_enabled():
        from .fact_extraction import (
            REVIEW_INSTRUCTIONS,
            apply_review,
            extract_document,
            review_prompt,
        )

        content = extract_document(workspace, module, group_name, group, content)
        if content.rules():
            reviewer = create_agent(name="ClaimReviewer", model=agent.model, instructions=REVIEW_INSTRUCTIONS)
            async with semaphore:
                verdict = await _run_with_retry(
                    Runner.run,
                    reviewer,
                    review_prompt(workspace, group, content),
                    max_turns=1,
                    timeout=module_agent_timeout(),
                    context=f"Review {module}/{group_name}",
                    status=status,
                    stage="fact_review",
                )
            apply_review(content, required_text(verdict, "rule review"))
    document = write_group_document(path, content)
    if not validate_group_document(path):
        raise ValueError(f"Invalid saved module knowledge for {module}/{group_name}.")
    return document
