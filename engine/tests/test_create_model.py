"""Tests for hub.agents.create_model() LLM backend resolution."""
import pytest

from repobrain_engine.hub.agents import create_model


def _make_settings(**overrides):
    """Build a minimal Settings-like object for create_model."""
    defaults = {
        "OPENAI_API_KEY": "",
        "OPENAI_BASE_URL": "",
        "OPENAI_MODEL": "gpt-4o-mini",
    }
    defaults.update(overrides)

    class _FakeSettings:
        pass

    s = _FakeSettings()
    for k, v in defaults.items():
        setattr(s, k, v)
    return s


def test_openai_key_only_binds_explicit_responses_client():
    """Standard OpenAI (key but no custom base URL) uses its own Responses API client."""
    settings = _make_settings(OPENAI_API_KEY="sk-test")
    result = create_model(settings)
    assert result.model == "gpt-4o-mini"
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


@pytest.mark.parametrize("base_url", ["", "https://api.openai.com/v1", "https://api.openai.com/v1/"])
def test_gpt6_on_openai_uses_responses_api(base_url):
    """Chat Completions on OpenAI refuses tools plus reasoning for GPT-6."""
    from agents import OpenAIResponsesModel

    settings = _make_settings(OPENAI_API_KEY="sk-test", OPENAI_BASE_URL=base_url, OPENAI_MODEL="gpt-6-luna")
    result = create_model(settings)
    assert isinstance(result, OpenAIResponsesModel)
    assert result.model == "gpt-6-luna"


def test_gpt6_name_on_custom_endpoint_stays_on_chat_completions():
    from agents.extensions.models.litellm_model import LitellmModel

    settings = _make_settings(OPENAI_BASE_URL="http://localhost:8000/v1", OPENAI_MODEL="gpt-6-luna")
    assert isinstance(create_model(settings), LitellmModel)


def test_default_model_request_shape(monkeypatch):
    """Offline: the default model is sent with its tools and no sampling limits."""
    import asyncio

    from agents import Agent, Runner, function_tool, set_tracing_disabled

    from repobrain_engine.config import Settings

    set_tracing_disabled(True)
    default = Settings.model_fields["OPENAI_MODEL"].default
    model = create_model(_make_settings(OPENAI_API_KEY="sk-test", OPENAI_MODEL=default))
    sent = {}

    class _Stop(Exception):
        pass

    async def fake_create(**kwargs):
        sent.update(kwargs)
        raise _Stop

    monkeypatch.setattr(model._client.responses, "create", fake_create)

    @function_tool
    def lookup(name: str) -> str:
        """Look up a symbol."""
        return name

    with pytest.raises(_Stop):
        asyncio.run(Runner.run(Agent(name="a", model=model, tools=[lookup]), "hi"))

    assert sent["model"] == "gpt-6-luna"
    assert [tool["name"] for tool in sent["tools"]] == ["lookup"]
    for key in ("temperature", "max_tokens", "max_output_tokens"):
        assert not isinstance(sent.get(key), (int, float))


def test_gpt6_with_reasoning_off_keeps_chat_completions(monkeypatch):
    from agents.extensions.models.litellm_model import LitellmModel

    monkeypatch.setenv("RB_REASONING_EFFORT", "none")
    settings = _make_settings(
        OPENAI_API_KEY="sk-test", OPENAI_BASE_URL="https://api.openai.com/v1", OPENAI_MODEL="gpt-6-luna"
    )
    assert isinstance(create_model(settings), LitellmModel)


def _function_call_response():
    from openai.types.responses import Response, ResponseFunctionToolCall

    return Response.model_construct(
        id="resp_1",
        output=[
            ResponseFunctionToolCall(
                type="function_call", call_id="call_1", name="lookup", arguments='{"name": "x"}'
            )
        ],
        usage=None,
    )


def _message_response():
    from openai.types.responses import Response, ResponseOutputMessage, ResponseOutputText

    text = ResponseOutputText(type="output_text", text="done", annotations=[])
    message = ResponseOutputMessage(
        id="msg_1", type="message", role="assistant", status="completed", content=[text]
    )
    return Response.model_construct(id="resp_2", output=[message], usage=None)


@pytest.mark.parametrize("effort", ["", "high", "none"])
@pytest.mark.parametrize("base_url", ["", "https://api.openai.com/v1"])
def test_factory_request_and_tool_round_trip(monkeypatch, base_url, effort):
    """Offline: real factory settings match the API that create_model selected."""
    import asyncio

    from agents import OpenAIResponsesModel, Runner, function_tool, set_tracing_disabled

    from repobrain_engine.hub.agents import build_single_turn_convention_agent

    set_tracing_disabled(True)
    monkeypatch.setenv("RB_REASONING_EFFORT", effort)
    model = create_model(
        _make_settings(OPENAI_API_KEY="sk-test", OPENAI_BASE_URL=base_url, OPENAI_MODEL="gpt-6-luna")
    )
    agent = build_single_turn_convention_agent(model)

    if not isinstance(model, OpenAIResponsesModel):
        # The official URL with "none" stays on Chat Completions.
        assert (base_url, effort) == ("https://api.openai.com/v1", "none")
        assert agent.model_settings.extra_body == {"reasoning_effort": "none"}
        return

    @function_tool
    def lookup(name: str) -> str:
        """Look up a symbol."""
        return name

    agent.tools = [lookup]
    replies = [_function_call_response(), _message_response()]
    requests = []

    async def fake_create(**kwargs):
        requests.append(kwargs)
        return replies[len(requests) - 1]

    monkeypatch.setattr(model._client.responses, "create", fake_create)
    result = asyncio.run(Runner.run(agent, "hi"))

    assert result.final_output == "done"
    assert len(requests) == 2
    assert any(item.get("type") == "function_call_output" for item in requests[1]["input"])
    for request in requests:
        assert not request.get("extra_body")
        reasoning = request.get("reasoning")
        assert getattr(reasoning, "effort", None) == (effort or None)


def test_factory_keeps_chat_settings_on_custom_endpoint(monkeypatch):
    from repobrain_engine.hub.agents import build_single_turn_convention_agent

    monkeypatch.setenv("RB_REASONING_EFFORT", "high")
    model = create_model(
        _make_settings(OPENAI_BASE_URL="http://localhost:8000/v1", OPENAI_MODEL="gpt-6-luna")
    )
    settings = build_single_turn_convention_agent(model).model_settings
    assert settings.extra_body == {"reasoning_effort": "high"}
    assert settings.reasoning is None


def test_custom_endpoint_without_model_inherits_the_default(monkeypatch):
    """OPENAI_MODEL unset: a custom endpoint is sent the default model name."""
    from agents.extensions.models.litellm_model import LitellmModel

    from repobrain_engine.config import Settings

    default = Settings.model_fields["OPENAI_MODEL"].default
    model = create_model(_make_settings(OPENAI_BASE_URL="http://localhost:11434/v1", OPENAI_MODEL=default))
    assert isinstance(model, LitellmModel)
    assert model.model == "openai/gpt-6-luna"
    assert model.base_url == "http://localhost:11434/v1"
