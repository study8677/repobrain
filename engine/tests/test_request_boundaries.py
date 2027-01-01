"""Use the real client factories, without sending requests to any provider."""

import asyncio
import os
from unittest.mock import patch

import pytest
from repobrain_engine import _cli_entry, config
from repobrain_engine.hub import _providers, _utils, agents
from repobrain_engine.hub.host_runner import HostRunnerModel
from repobrain_engine.hub.storage import atomic_write_text


@pytest.mark.asyncio
async def test_models_are_bound_to_their_workspace_across_interleaved_requests(tmp_path, monkeypatch):
    for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE", "RB_HOST_RUNNER"):
        monkeypatch.delenv(k, raising=False)
    a, b = tmp_path / "a", tmp_path / "b"
    atomic_write_text(
        a / ".env", "OPENAI_BASE_URL=https://custom.invalid/v1\nOPENAI_API_KEY=demo-alpha\n"
    )
    atomic_write_text(b / ".env", "RB_HOST_RUNNER=codex\n")
    with patch.dict(os.environ, {}):

        async def create(path):
            with config.use_workspace_settings(path):
                result = agents.create_model(config.get_settings())
                await asyncio.sleep(0)
                assert config.active_workspace_root() == path
                return result

        assert isinstance(await create(b), HostRunnerModel)
        first = await create(a)
        second = await create(b)
        assert isinstance(second, HostRunnerModel)
        assert first.api_key == "demo-alpha" and first.base_url == "https://custom.invalid/v1"
        model_a, model_b = await asyncio.gather(create(a), create(b))
        assert model_a.api_key == "demo-alpha" and isinstance(model_b, HostRunnerModel)
        assert "OPENAI_API_KEY" not in os.environ and "OPENAI_API_BASE" not in os.environ


@pytest.mark.asyncio
async def test_failover_and_exceptions_do_not_escape_the_operation(tmp_path, capsys):
    providers = [
        _providers.ProviderConfig("model", "https://one.invalid", "demo-primary"),
        _providers.ProviderConfig("model", "https://two.invalid", "demo-secondary"),
    ]

    async def run():
        model = agents.create_model(config.get_settings())
        if model.base_url == providers[0].base_url:
            raise RuntimeError("503 demo-primary Authorization: Bearer marker-never-log")
        assert model.api_key == "demo-secondary"
        raise ValueError("stopped")

    with config.use_workspace_settings(tmp_path):
        with pytest.raises(ValueError, match="stopped"):
            await _providers.run_with_provider_failover(run, providers=providers)
        assert _providers.current_provider_override() is None
    output = capsys.readouterr().err
    assert "503" in output
    assert "marker-never-log" not in output and "demo-primary" not in output


@pytest.mark.parametrize("args", [[], ["--json"]])
@pytest.mark.parametrize("kind", [ValueError, RuntimeError])
def test_cli_debug_and_json_failures_redact_before_rendering(tmp_path, monkeypatch, capsys, args, kind):
    monkeypatch.setenv("DEBUG_MODE", "true")
    monkeypatch.setenv("WORKSPACE_PATH", str(tmp_path))

    def fail(*args):
        raise kind("bad gateway Authorization: Bearer marker-never-log")

    monkeypatch.setattr(_cli_entry, "_run_ask_pipeline", fail)
    with pytest.raises(SystemExit) as error:
        _cli_entry.ask_main(["example", "--workspace", str(tmp_path), *args])
    assert error.value.code == 1
    output = capsys.readouterr().err
    assert "bad gateway" in output and "marker-never-log" not in output


def test_scoped_key_redaction_does_not_require_process_environment(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    atomic_write_text(tmp_path / ".env", "OPENAI_API_KEY=demo-workspace-value\n")
    with config.use_workspace_settings(tmp_path):
        assert _utils.redact_secrets("failure demo-workspace-value") == "failure <redacted>"


@pytest.mark.asyncio
async def test_last_provider_exception_is_redacted_before_override_is_released():
    providers = [
        _providers.ProviderConfig("a", api_key="temporary-original"),
        _providers.ProviderConfig("b", api_key="temporary-backup"),
    ]

    async def op():
        active = _providers.current_provider_override()
        raise RuntimeError(f"503 {active.api_key}")

    with pytest.raises(RuntimeError) as failure:
        await _providers.run_with_provider_failover(op, providers=providers)
    assert "503" in str(failure.value) and "temporary-backup" not in str(failure.value)
    assert _providers.current_provider_override() is None


def test_workspace_override_for_api_concurrency(tmp_path, monkeypatch):
    monkeypatch.delenv("RB_API_CONCURRENCY", raising=False)
    atomic_write_text(tmp_path / ".env", "RB_API_CONCURRENCY=2\n")
    with config.use_workspace_settings(tmp_path):
        assert _utils.api_concurrency() == 2
    atomic_write_text(tmp_path / ".env", "RB_API_CONCURRENCY=0\n")
    with (
        pytest.raises(ValueError, match="RB_API_CONCURRENCY"),
        config.use_workspace_settings(tmp_path),
    ):
        _utils.api_concurrency()
