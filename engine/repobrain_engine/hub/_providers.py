"""Multi-provider LLM failover for the Knowledge Hub.

The hub talks to a single OpenAI-compatible endpoint by default
(``OPENAI_BASE_URL`` / ``OPENAI_API_KEY`` / ``OPENAI_MODEL``).  When that
endpoint suffers a *sustained* outage, same-provider retries cannot help —
every retry hits the same dead host.  This module adds an opt-in ordered
list of backup providers (``RB_LLM_FALLBACKS``) plus a wrapper that re-runs
an operation against the next provider when the active one keeps failing
with a transient/provider error.

Behaviour is unchanged when ``RB_LLM_FALLBACKS`` is unset: the chain holds
exactly one provider and the wrapper is a pass-through with no environment
mutation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

from repobrain_engine.config import (
    COMPATIBLE_DEFAULT_MODEL,
    OPENAI_DEFAULT_MODEL,
    is_openai_endpoint,
)

if TYPE_CHECKING:
    from repobrain_engine.config import Settings

logger = logging.getLogger(__name__)

T = TypeVar("T")

# Substrings (lower-cased) that mark an error as a transient provider failure.
# Kept as the single source of truth for both the retry path and failover.
_RETRYABLE_KEYWORDS = (
    "timeout",
    "gateway time-out",
    "504",
    "connection",
    "network",
    "unreachable",
    "refused",
    "rate limit",
    "ratelimit",
    "429",
    "502",
    "503",
    "500",
    "serviceunavailable",
    "service unavailable",
    "service temporarily unavailable",
    "temporarily unavailable",
    "bad gateway",
    "internalservererror",
    "internal server error",
)


def is_retryable_provider_error(
    exc: Exception,
    *,
    retry_bare_timeout: bool = True,
) -> bool:
    """Return True for transient model/provider failures worth retrying.

    LiteLLM often wraps a provider 503 in an exception whose text preserves
    the wording ("Service temporarily unavailable") but not the numeric
    code, so the classifier matches on both.

    When ``retry_bare_timeout`` is False, a bare ``TimeoutError()`` /
    ``asyncio.TimeoutError()`` with an empty message (indicating our own
    ``asyncio.wait_for`` deadline elapsed) is treated as non-retryable.
    """
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return retry_bare_timeout or bool(str(exc).strip())
    msg = f"{type(exc).__module__}.{type(exc).__name__}: {exc}".lower()
    return any(keyword in msg for keyword in _RETRYABLE_KEYWORDS)


@dataclass(frozen=True)
class ProviderConfig:
    """One LLM endpoint: an OpenAI-compatible base URL, key, and model."""

    model: str
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    label: str = "primary"


def get_provider_chain(settings: Settings) -> list[ProviderConfig]:
    """Build the ordered provider list: primary first, then fallbacks.

    The primary comes from the ``OPENAI_*`` settings.  Fallbacks are parsed
    from the ``RB_LLM_FALLBACKS`` env var — a JSON array of objects with
    optional ``base_url`` / ``api_key`` / ``model`` / ``label`` keys; a
    missing ``api_key`` inherits the primary key. Omitted models use the
    fallback endpoint's default unless the primary model was pinned.
    Custom endpoints still require an explicit opt-in to Luna. A
    malformed value degrades to the primary alone and never breaks the
    default path.
    """
    primary = ProviderConfig(
        model=settings.OPENAI_MODEL,
        base_url=settings.OPENAI_BASE_URL,
        api_key=settings.OPENAI_API_KEY,
        label="primary",
    )
    chain = [primary]

    raw = os.environ.get("RB_LLM_FALLBACKS", "").strip()
    if not raw:
        return chain

    try:
        entries = json.loads(raw)
    except (ValueError, TypeError) as exc:
        logger.warning("Ignoring invalid RB_LLM_FALLBACKS (not JSON): %s", exc)
        return chain
    if not isinstance(entries, list):
        logger.warning("Ignoring RB_LLM_FALLBACKS: expected a JSON array")
        return chain

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            logger.warning("Skipping non-object RB_LLM_FALLBACKS entry #%d", idx)
            continue
        base_url = str(entry.get("base_url") or "").strip()
        inherited_model = primary.model
        if (
            is_openai_endpoint(primary.base_url)
            and not is_openai_endpoint(base_url)
            and primary.model.removeprefix("openai/") == OPENAI_DEFAULT_MODEL
        ):
            inherited_model = COMPATIBLE_DEFAULT_MODEL
        elif (
            not is_openai_endpoint(primary.base_url)
            and is_openai_endpoint(base_url)
            and primary.model == COMPATIBLE_DEFAULT_MODEL
            and "OPENAI_MODEL" not in settings.model_fields_set
        ):
            inherited_model = OPENAI_DEFAULT_MODEL
        model = str(entry.get("model") or inherited_model).strip()
        if not model:
            logger.warning("Skipping RB_LLM_FALLBACKS entry #%d: empty model", idx)
            continue
        chain.append(
            ProviderConfig(
                model=model,
                base_url=base_url,
                api_key=str(entry.get("api_key") or primary.api_key),
                label=str(entry.get("label") or f"fallback{idx + 1}"),
            )
        )
    return chain


_active_provider_override: ContextVar[ProviderConfig | None] = ContextVar(
    "repobrain_active_provider_override",
    default=None,
)


def current_provider_override() -> ProviderConfig | None:
    """Return the task-local failover provider, if active."""
    return _active_provider_override.get()


def activate_provider(provider: ProviderConfig) -> None:
    """Bind ``provider`` to the current async task context without mutating os.environ."""
    _active_provider_override.set(provider)


@contextmanager
def use_provider(provider: ProviderConfig) -> Iterator[None]:
    """Temporarily bind ``provider`` to the current task context and restore on exit."""
    token = _active_provider_override.set(provider)
    try:
        yield
    finally:
        _active_provider_override.reset(token)


async def run_with_provider_failover(
    operation: Callable[[], Awaitable[T]],
    *,
    providers: list[ProviderConfig],
    is_retryable: Callable[[Exception], bool] | None = None,
    label: str = "operation",
) -> T:
    """Run ``operation`` against each provider until one succeeds.

    With a single provider the behaviour is unchanged: the operation runs
    once and the context is left untouched.  With fallbacks configured, a
    transient/provider failure (per ``is_retryable``) on the active provider
    triggers a task-scoped switch to the next provider and a full re-run,
    restoring the prior context on exit without mutating ``os.environ``.
    """
    if is_retryable is None:
        is_retryable = is_retryable_provider_error

    # No fallback configured: preserve the exact default behaviour.
    if len(providers) <= 1:
        return await operation()

    prior = _active_provider_override.get()
    last_exc: Exception | None = None
    try:
        for idx, provider in enumerate(providers):
            activate_provider(provider)
            try:
                return await operation()
            except Exception as exc:
                from ._utils import redact_secrets

                last_exc = exc
                is_last = idx >= len(providers) - 1
                if is_last or not is_retryable(exc):
                    clean = redact_secrets(exc)
                    if clean != str(exc):
                        raise RuntimeError(f"{type(exc).__name__}: {clean}") from None
                    raise
                raw_msg = redact_secrets(exc).replace("\n", " ").replace("\r", "")[:150]
                next_label = providers[idx + 1].label
                print(
                    redact_secrets(
                        f"  ⚠ Provider '{provider.label}' failed for {label}: "
                        f"{raw_msg or type(exc).__name__}. "
                        f"Failing over to '{next_label}'..."
                    ),
                    file=sys.stderr,
                )
    finally:
        _active_provider_override.set(prior)

    # Unreachable: the loop returns on success or raises on the last provider.
    assert last_exc is not None
    raise last_exc
