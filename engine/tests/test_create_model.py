"""Tests for hub.agents.create_model() LLM backend resolution."""

import json

import pytest
from pydantic import ValidationError
from repobrain_engine.config import OPENAI_URL, Settings, use_request_settings
from repobrain_engine.hub.agents import build_refresh_swarm, create_model
from repobrain_engine.hub.storage import atomic_write_text


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_MODEL",
        "RB_REASONING_EFFORT",
        "RB_HOST_RUNNER",
    ):
        monkeypatch.delenv(key, raising=False)


def _make_settings(**overrides):
    return Settings(_env_file=None, **overrides)


def test_openai_key_only_binds_explicit_responses_client():
    """Standard OpenAI (key but no custom base URL) uses its own Responses API client."""
    settings = _make_settings(OPENAI_API_KEY="sk-test")
    result = create_model(settings)
    assert result.model == "gpt-6-luna"
    assert result._client.api_key == settings.OPENAI_API_KEY
    assert str(result._client.base_url).rstrip("/") == "https://api.openai.com/v1"


def test_base_url_routes_through_litellm():
    """Custom base URL (Ollama, NVIDIA, etc.) routes through litellm."""
    settings = _make_settings(OPENAI_BASE_URL="http://localhost:11434/v1")
    result = create_model(settings)
    from agents.extensions.models.litellm_model import LitellmModel

    assert isinstance(result, LitellmModel)
    assert result.model == "openai/gpt-4o-mini"
    assert result.base_url == settings.OPENAI_BASE_URL


def test_base_url_without_key_sends_placeholder_key():
    """A keyless server works with a blank key; the OpenAI client needs one."""
    settings = _make_settings(OPENAI_BASE_URL="http://localhost:8000/v1")
    result = create_model(settings)
    assert result.api_key == "no-key-required"


def test_fallback_without_key_or_base_url_keeps_key_unset():
    """A fallback on the default OpenAI endpoint gets no placeholder key."""
    from repobrain_engine.hub._providers import ProviderConfig, use_provider

    settings = _make_settings(OPENAI_BASE_URL="http://localhost:8000/v1")
    with use_provider(ProviderConfig(model="gpt-4o-mini")):
        result = create_model(settings)
    assert result.base_url == "https://api.openai.com/v1"
    assert result.api_key is None


def test_keyless_fallback_with_base_url_sends_placeholder_key():
    from repobrain_engine.hub._providers import ProviderConfig, use_provider

    settings = _make_settings(OPENAI_API_KEY="sk-primary")
    fallback = ProviderConfig(model="local", base_url="http://localhost:11434/v1")
    with use_provider(fallback):
        result = create_model(settings)
    assert result.base_url == "http://localhost:11434/v1"
    assert result.api_key == "no-key-required"


def test_base_url_with_key_routes_through_litellm():
    """Custom base URL + API key (NVIDIA) routes through litellm, not raw."""
    settings = _make_settings(
        OPENAI_BASE_URL="https://integrate.api.nvidia.com/v1",
        OPENAI_API_KEY="nvapi-test-key",
        OPENAI_MODEL="moonshotai/kimi-k2.5",
    )
    result = create_model(settings)
    assert result.api_key == settings.OPENAI_API_KEY
    assert result.base_url == settings.OPENAI_BASE_URL
    assert result.model == "openai/moonshotai/kimi-k2.5"


def test_rb_setup_openai_config_ignores_unrelated_provider_attrs():
    settings = _make_settings(
        GOOGLE_API_KEY="goog-key-123",
        OPENAI_BASE_URL="https://api.deepseek.com/v1",
        OPENAI_API_KEY="deepseek-key",
        OPENAI_MODEL="deepseek-chat",
    )
    result = create_model(settings)
    assert result.api_key == settings.OPENAI_API_KEY
    assert result.base_url == settings.OPENAI_BASE_URL
    assert result.model == "openai/deepseek-chat"


def test_no_config_raises_value_error():
    settings = _make_settings()
    with pytest.raises(ValueError, match="No LLM configured"):
        create_model(settings)


def test_provider_qualified_models_need_their_own_endpoint():
    with pytest.raises(ValueError, match="OPENAI_BASE_URL"):
        create_model(_make_settings(OPENAI_MODEL="vendor/custom", OPENAI_API_KEY="offline"))
    model = create_model(_make_settings(OPENAI_MODEL="openai/gpt-6-luna", OPENAI_API_KEY="offline"))
    assert model.model == "gpt-6-luna"


def test_reasoning_env_precedence_and_refresh_fingerprint(tmp_path, monkeypatch):
    from repobrain_engine.hub.refresh_lifecycle import generation_config

    dotenv = tmp_path / ".env"
    atomic_write_text(dotenv, 'OPENAI_API_KEY=offline\nRB_REASONING_EFFORT=" High "\n')
    first = Settings(_env_file=dotenv)
    assert first.RB_REASONING_EFFORT == "high"
    monkeypatch.setenv("RB_REASONING_EFFORT", "none")
    second = Settings(_env_file=dotenv)
    assert second.RB_REASONING_EFFORT == "none"
    assert generation_config(first)["fingerprint"] != generation_config(second)["fingerprint"]
    monkeypatch.setenv("RB_REASONING_EFFORT", "  ")
    assert Settings(_env_file=dotenv).RB_REASONING_EFFORT == ""
    monkeypatch.setenv("RB_REASONING_EFFORT", "unknown")
    with pytest.raises(ValidationError, match="RB_REASONING_EFFORT"):
        Settings(_env_file=dotenv)


def test_api_base_process_override_and_explicit_model(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    atomic_write_text(dotenv, f"OPENAI_BASE_URL={OPENAI_URL}\nOPENAI_API_KEY=offline\n")
    monkeypatch.setenv("OPENAI_API_BASE", "https://custom.invalid/v1")
    model = create_model(Settings(_env_file=dotenv))
    assert model.model == "openai/gpt-4o-mini"
    assert model.base_url == "https://custom.invalid/v1"
    monkeypatch.setenv("OPENAI_MODEL", "my-provider/my-model")
    assert create_model(Settings(_env_file=dotenv)).model == "openai/my-provider/my-model"
    monkeypatch.setenv("OPENAI_BASE_URL", "https://other.invalid/api")
    assert create_model(Settings(_env_file=dotenv)).base_url == "https://other.invalid/api"


def test_blank_base_url_does_not_mask_custom_api_base(tmp_path, monkeypatch):
    dotenv = tmp_path / ".env"
    atomic_write_text(dotenv, "OPENAI_BASE_URL=\nOPENAI_API_BASE=https://custom.invalid/v1\n")
    assert Settings(_env_file=dotenv).OPENAI_BASE_URL == "https://custom.invalid/v1"
    monkeypatch.setenv("OPENAI_BASE_URL", " ")
    monkeypatch.setenv("OPENAI_API_BASE", "https://other.invalid/v1")
    model = create_model(Settings(_env_file=dotenv))
    assert model.base_url == "https://other.invalid/v1"
    assert model.model == "openai/gpt-4o-mini"


@pytest.mark.parametrize("endpoint", [{}, {"base_url": OPENAI_URL}], ids=["implicit", "explicit"])
def test_openai_fallback_from_custom_primary(monkeypatch, endpoint):
    from repobrain_engine.hub._providers import get_provider_chain, use_provider

    fallback = {**endpoint, "api_key": "offline"}
    entries = [
        fallback,
        {**fallback, "model": "gpt-4o-mini"},
        {"base_url": "https://backup.invalid/v1"},
    ]
    monkeypatch.setenv("RB_LLM_FALLBACKS", json.dumps(entries))
    settings = _make_settings(OPENAI_BASE_URL="https://custom.invalid/v1")
    primary, official, pinned, custom = get_provider_chain(settings)
    assert primary.model == custom.model == pinned.model == "gpt-4o-mini"
    assert official.model == "gpt-6-luna"
    with use_provider(official):
        assert create_model(settings).model == "gpt-6-luna"


@pytest.mark.parametrize("model", ["gpt-4o-mini", "my-model"])
def test_openai_fallback_inherits_explicit_primary_model(monkeypatch, model):
    from repobrain_engine.hub._providers import get_provider_chain

    monkeypatch.setenv("RB_LLM_FALLBACKS", '[{"api_key":"offline"}]')
    settings = _make_settings(OPENAI_BASE_URL="https://custom.invalid/v1", OPENAI_MODEL=model)
    assert get_provider_chain(settings)[1].model == model


def test_custom_fallback_requires_explicit_luna(monkeypatch):
    from repobrain_engine.hub._providers import get_provider_chain, use_provider

    monkeypatch.setenv(
        "RB_LLM_FALLBACKS",
        '[{"base_url":"https://custom.invalid/v1"},'
        '{"base_url":"https://custom.invalid/v1","model":"gpt-6-luna"}]',
    )
    settings = _make_settings(OPENAI_API_KEY="offline", RB_REASONING_EFFORT="high")
    primary, implicit, explicit = get_provider_chain(settings)
    assert primary.model == "gpt-6-luna"
    assert implicit.model == "gpt-4o-mini"
    with use_provider(explicit):
        model = create_model(settings)
        assert model.model == "openai/gpt-6-luna"
        assert model.base_url == explicit.base_url
    assert create_model(settings).model == "gpt-6-luna"


@pytest.mark.parametrize(
    "name",
    [
        "gpt-6-astra",
        "gpt-6.1-sol",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.3-astra",
    ],
)
def test_hosted_models_requiring_reasoning(name):
    from agents import OpenAIResponsesModel

    settings = _make_settings(OPENAI_API_KEY="offline", OPENAI_BASE_URL=OPENAI_URL, OPENAI_MODEL=name)
    assert isinstance(create_model(settings), OpenAIResponsesModel)
    settings.RB_REASONING_EFFORT = "none"
    with pytest.raises(ValueError, match="RB_REASONING_EFFORT=none"):
        create_model(settings)
    settings.OPENAI_BASE_URL = "https://custom.invalid/v1"
    assert create_model(settings).base_url == settings.OPENAI_BASE_URL


def test_invalid_luna_effort_and_unknown_model_ids():
    settings = _make_settings(
        OPENAI_BASE_URL=OPENAI_URL,
        OPENAI_API_KEY="offline",
        RB_REASONING_EFFORT="minimal",
    )
    with pytest.raises(ValueError, match="RB_REASONING_EFFORT=minimal"):
        create_model(settings)
    settings.OPENAI_MODEL = "gpt-6-luna-preview-custom"
    assert create_model(settings).model == "openai/gpt-6-luna-preview-custom"
    settings.OPENAI_MODEL = "gpt-4o-mini"
    assert create_model(settings).model == "openai/gpt-4o-mini"


def test_refresh_handoffs_keep_model_request_settings():
    configured = _make_settings(OPENAI_API_KEY="offline", RB_REASONING_EFFORT="max")
    model = create_model(configured)
    with use_request_settings(_make_settings(RB_REASONING_EFFORT="none")):
        analyst = build_refresh_swarm(model)
        reviewer = analyst.handoffs[0]
        writer = reviewer.handoffs[0]
        for agent in (analyst, reviewer, writer):
            assert agent.model_settings.reasoning.effort == "max"
            assert agent.model_settings.store is False
            assert agent.model_settings.extra_body is None
