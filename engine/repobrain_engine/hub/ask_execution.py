"""Execution, timeout, retry and sanitized streaming for answer models."""

from __future__ import annotations

import asyncio
import os
import sys
from typing import TYPE_CHECKING

from ._providers import is_retryable_provider_error
from ._utils import redact_secrets

if TYPE_CHECKING:
    from agents import Agent
    from agents.result import RunResultStreaming


def _get_ask_retry_config() -> tuple[int, float]:
    """Return retry settings for transient ask-time model failures."""
    try:
        max_retries = max(0, int(os.environ.get("RB_ASK_RETRY_COUNT", "3")))
    except (TypeError, ValueError):
        max_retries = 3
    try:
        base_delay = max(0.0, float(os.environ.get("RB_ASK_RETRY_DELAY", "5.0")))
    except (TypeError, ValueError):
        base_delay = 5.0
    return max_retries, base_delay


def _answer_text(output: object) -> str:
    """Require actual text. A missing SDK output is a failed request."""
    if not isinstance(output, str) or not output.strip():
        raise ValueError("Model returned empty or invalid answer text.")
    return output


async def _run_with_optional_stream(
    agent: "Agent",
    prompt: str,
    max_turns: int = 50,
    timeout: float | None = None,
    stream_enabled: bool = False,
    progress_label: str | None = None,
    json_output: bool = False,
) -> str:
    """Retry transient errors only. Never retry or orphan a cancelled stream."""
    from agents import RunConfig, Runner

    config = RunConfig(tracing_disabled=True)

    async def run_one() -> str:
        if not stream_enabled:
            result = await Runner.run(agent, prompt, max_turns=max_turns, run_config=config)
            return _answer_text(result.final_output)

        stream = Runner.run_streamed(agent, prompt, max_turns=max_turns, run_config=config)
        try:
            return await _consume_stream_events(stream, progress_label)
        except (Exception, asyncio.CancelledError):
            if not getattr(stream, "is_complete", False):
                stream.cancel()
            raise

    max_retries, base_delay = _get_ask_retry_config()
    deadline = timeout if timeout and timeout > 0 else None
    for attempt in range(max_retries + 1):
        try:
            text = await asyncio.wait_for(run_one(), timeout=deadline)
            # Structured replies are sanitized per field immediately after
            # decoding. Redacting a raw string can remove its closing quote.
            return text if json_output else redact_secrets(text)
        except Exception as exc:
            if attempt == max_retries or not is_retryable_provider_error(exc):
                raise
            delay = base_delay * (2**attempt)
            label = f" ({redact_secrets(progress_label)})" if progress_label else ""
            detail = " ".join(redact_secrets(exc).splitlines())[:150] or type(exc).__name__
            print(
                f"  ⚠ Ask attempt {attempt + 1} failed{label}: {detail}. Retrying in {delay}s...",
                file=sys.stderr,
            )
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable ask retry state")


async def _consume_stream_events(
    stream_result: "RunResultStreaming",
    progress_label: str | None = None,
) -> str:
    """Consume streaming events and return final output."""
    from agents import ItemHelpers

    if progress_label:
        print(f"[stream] {redact_secrets(progress_label)}", file=sys.stderr, flush=True)

    async for event in stream_result.stream_events():
        if event.type == "raw_response_event":
            continue
        elif event.type == "agent_updated_stream_event":
            print(
                f"[stream] → Agent: {redact_secrets(event.new_agent.name)}",
                file=sys.stderr,
                flush=True,
            )
        elif event.type == "run_item_stream_event":
            item = event.item
            if item.type == "tool_call_item":
                print("[stream] ⚙ Calling tool...", file=sys.stderr, flush=True)
            elif item.type == "tool_call_output_item":
                output_preview = redact_secrets(getattr(item, "output", ""))[:100]
                print(
                    f"[stream] ⚙ Tool output: {output_preview}...",
                    file=sys.stderr,
                    flush=True,
                )
            elif item.type == "message_output_item":
                content = redact_secrets(ItemHelpers.text_message_output(item))
                if content:
                    preview = content[:200] if len(content) > 200 else content
                    if len(content) > 200:
                        preview += "..."
                    print(
                        f"[stream] 📝 {preview}",
                        file=sys.stderr,
                        flush=True,
                    )

    return _answer_text(stream_result.final_output)
