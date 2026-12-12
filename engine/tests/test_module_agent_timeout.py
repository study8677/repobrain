"""Tests for the per-group module budget (#138).

The engine defaults ``RB_HOST_TIMEOUT_SECONDS`` to 600, but the setup examples
used to set 240, and the outer ``RB_MODULE_AGENT_TIMEOUT_SECONDS`` cap was a
flat 300, so a group that used its whole host call was cut off. The simulated
runner below runs at 1:1000 speed: 310 simulated seconds take 0.31 real
seconds, and it raises the same error the generic host runner raises when its
own timeout expires first.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from repobrain_engine.hub.refresh_pipeline import (
    DEFAULT_HOST_TIMEOUT_SECONDS,
    MODULE_TIMEOUT_OVERHEAD_SECONDS,
    _run_with_retry,
    module_agent_timeout,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SIMULATED_GROUP_SECONDS = 310.0


class SimulatedClock:
    """Mocked clock: the runner reports how long the group took."""

    def __init__(self) -> None:
        self.now = 0.0

    def advance(self, seconds: float) -> None:
        self.now += seconds


def simulated_runner(
    clock: SimulatedClock,
    budget: float,
    sim_seconds: float = SIMULATED_GROUP_SECONDS,
):
    """A runner that takes ``sim_seconds`` of simulated time.

    The host runner stops itself once its own timeout expires, which for a
    module group is the outer budget, so the simulation raises the same error
    when the simulated elapsed time passes ``budget``.
    """

    async def run(_agent, _prompt, **kwargs):
        del kwargs
        clock.advance(sim_seconds)
        if clock.now > budget:
            raise TimeoutError(f"Generic host runner timed out after {int(budget)}s.")
        return SimpleNamespace(final_output="# Module docs")

    return run


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("RB_MODULE_AGENT_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("RB_HOST_TIMEOUT_SECONDS", raising=False)
    return monkeypatch


def test_recommended_setup_lets_a_310_second_group_finish(clean_env):
    """With no overrides the outer budget clears the 600s host default."""
    budget = module_agent_timeout()
    assert budget == DEFAULT_HOST_TIMEOUT_SECONDS + MODULE_TIMEOUT_OVERHEAD_SECONDS
    assert budget > SIMULATED_GROUP_SECONDS

    clock = SimulatedClock()
    result = _run_with_retry_sync(
        simulated_runner(clock, budget), timeout=budget, max_retries=0
    )
    assert result.final_output == "# Module docs"
    assert clock.now == SIMULATED_GROUP_SECONDS


def test_explicit_240_override_still_times_out(clean_env):
    """An existing install that pins 240s keeps that limit."""
    clean_env.setenv("RB_MODULE_AGENT_TIMEOUT_SECONDS", "240")
    budget = module_agent_timeout()
    assert budget == 240.0

    clock = SimulatedClock()
    with pytest.raises(TimeoutError, match="timed out after 240s"):
        _run_with_retry_sync(simulated_runner(clock, budget), timeout=budget, max_retries=0)


def test_derived_budget_follows_a_lowered_host_timeout(clean_env):
    """A user who lowers the host timeout gets the matching outer budget."""
    clean_env.setenv("RB_HOST_TIMEOUT_SECONDS", "240")
    assert module_agent_timeout() == 240.0 + MODULE_TIMEOUT_OVERHEAD_SECONDS


def test_setup_examples_use_the_host_default():
    """The three setup documents no longer shorten the 600s engine default."""
    for name in ("INSTALL.md", "AI_INSTALL.md", "commands/rb-setup.md"):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert "RB_HOST_TIMEOUT_SECONDS=240" not in text, name
        assert "RB_HOST_TIMEOUT_SECONDS=600" in text, name


def _run_with_retry_sync(runner, *, timeout, max_retries):
    import asyncio

    return asyncio.run(
        _run_with_retry(
            runner,
            None,
            "prompt",
            max_turns=3,
            timeout=timeout,
            max_retries=max_retries,
            context="module/group",
        )
    )
