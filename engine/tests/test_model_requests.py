"""Offline checks at the HTTP boundary of the real Agents SDK and LiteLLM."""

import json
import sys
from importlib.util import find_spec

import httpx
import pytest
from repobrain_engine.config import OPENAI_URL, get_settings, use_workspace_settings
from repobrain_engine.hub.ask_execution import _run_with_optional_stream
from repobrain_engine.hub.ask_readers import answer_from_documents
from repobrain_engine.hub.storage import atomic_write_text

_CUSTOM = "https://gateway.invalid/v1"
_FUNCTION = {
    "name": "read_file",
    "arguments": json.dumps({"file_path": "auth.py", "start_line": 1, "end_line": 1}),
}


def _responses_reply(turn, text, model):
    if turn == 2:
        output = [
            {"type": "function_call", "id": "fc_1", "call_id": "call_1", **_FUNCTION},
        ]
    else:
        output = [
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "id": f"msg_{turn}",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        ]
    return {
        "id": f"resp_{turn}",
        "object": "response",
        "status": "completed",
        "created_at": 1,
        "model": model,
        "output": output,
        "tools": [],
        "tool_choice": "auto",
        "parallel_tool_calls": False,
    }


def _chat_reply(turn, text, model):
    message = {"role": "assistant", "content": text}
    if turn == 2:
        message["content"] = None
        message["tool_calls"] = [{"type": "function", "id": "call_1", "function": _FUNCTION}]
    return {
        "id": f"chatcmpl_{turn}",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": "tool_calls" if turn == 2 else "stop",
            }
        ],
    }


@pytest.fixture
def requests_sent(monkeypatch):
    """Let the router select a reader, then have it read a real file and answer."""
    requests = []

    def intercept(http):
        async def send(self, request, **kwargs):
            data = json.loads(request.content)
            requests.append((str(request.url), data))
            turn = len(requests)
            text = "MODULES: auth" if turn == 1 else "verified"
            if request.url.path.endswith("/responses"):
                reply = _responses_reply(turn, text, data["model"])
            else:
                reply = _chat_reply(turn, text, data["model"])
            return http.Response(200, request=request, json=reply)

        monkeypatch.setattr(http.AsyncClient, "send", send)

    # LiteLLM uses httpx. Recent versions of the OpenAI SDK use httpx2.
    intercept(httpx)
    if find_spec("httpx2"):
        import httpx2

        intercept(httpx2)
    return requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url, model, effort, route",
    [
        ("", "", "", "responses"),
        ("", "", "none", "responses"),
        ("", "gpt-4o-mini", "", "responses"),
        (OPENAI_URL + "/", "", "high", "responses"),
        (OPENAI_URL, "", "none", "chat/completions"),
        (OPENAI_URL, "gpt-6-sol", "none", "chat/completions"),
        (OPENAI_URL, "gpt-6.1-terra", "none", "responses"),
        (_CUSTOM, "gpt-6-luna", "high", "chat/completions"),
        (_CUSTOM, "gpt-6-luna", "", "chat/completions"),
        (_CUSTOM, "deepseek-chat", "none", "chat/completions"),
        (_CUSTOM, "", "none", "chat/completions"),
    ],
)
async def test_tool_enabled_document_reader(
    tmp_path,
    monkeypatch,
    requests_sent,
    base_url,
    model,
    effort,
    route,
):
    for key in (
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_MODEL",
        "OPENAI_API_KEY",
        "RB_REASONING_EFFORT",
        "STREAM_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    atomic_write_text(
        tmp_path / ".env",
        f"OPENAI_API_KEY=offline\nOPENAI_API_BASE={base_url}\nOPENAI_MODEL={model}\n"
        f"RB_REASONING_EFFORT={effort}\n",
    )
    atomic_write_text(tmp_path / ".repobrain/agents/auth.md", "Inspect auth.py.")
    atomic_write_text(tmp_path / ".repobrain/map.md", "auth")
    atomic_write_text(tmp_path / "auth.py", "def login(): pass\n")

    with use_workspace_settings(tmp_path):
        assert get_settings().RB_REASONING_EFFORT == effort
        result = await answer_from_documents(tmp_path, "Where is login?", _run_with_optional_stream)

    assert result.answer == "verified"
    assert len(requests_sent) == 3
    for url, body in requests_sent:
        assert url == f"{base_url.rstrip('/') or OPENAI_URL}/{route}"
        assert body["model"] == (model or ("gpt-4o-mini" if base_url == _CUSTOM else "gpt-6-luna"))
        assert (
            not {
                "temperature",
                "top_p",
                "max_tokens",
                "max_output_tokens",
                "_skip_responses_api_bridge",
                "allowed_openai_params",
            }
            & body.keys()
        )
        if route == "responses":
            assert body["store"] is False
            assert "reasoning_effort" not in body
            if effort:
                assert body["reasoning"] == {"effort": effort}
            else:
                assert "reasoning" not in body
        else:
            assert "reasoning" not in body
            if effort:
                assert body["reasoning_effort"] == effort
            else:
                assert "reasoning_effort" not in body
            if base_url == _CUSTOM:
                assert "store" not in body
            else:
                assert body["store"] is False
    reader = requests_sent[1][1]
    assert any(tool.get("function", tool)["name"] == "read_file" for tool in reader["tools"])
    final = requests_sent[2][1]
    if route == "responses":
        item = next(item for item in final["input"] if item.get("type") == "function_call_output")
        assert item["call_id"] == "call_1" and "def login()" in item["output"]
    else:
        item = next(item for item in final["messages"] if item["role"] == "tool")
        assert item["tool_call_id"] == "call_1" and "def login()" in item["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url, effort", [("", ""), (OPENAI_URL, "high")])
async def test_responses_replays_reasoning_item_with_tool_result(
    tmp_path, monkeypatch, requests_sent, base_url, effort
):
    reasoning = {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [],
        "encrypted_content": "synthetic-opaque-reasoning==",
    }
    original = _responses_reply

    def reply_with_reasoning(turn, text, model):
        reply = original(turn, text, model)
        if turn == 2:
            reply["output"].insert(0, dict(reasoning))
        return reply

    monkeypatch.setattr(sys.modules[__name__], "_responses_reply", reply_with_reasoning)
    for key in (
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_MODEL",
        "OPENAI_API_KEY",
        "RB_REASONING_EFFORT",
        "STREAM_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RB_ASK_RETRY_COUNT", "0")
    atomic_write_text(
        tmp_path / ".env",
        f"OPENAI_API_KEY=offline\nOPENAI_BASE_URL={base_url}\nRB_REASONING_EFFORT={effort}\n",
    )
    atomic_write_text(tmp_path / ".repobrain/agents/auth.md", "Inspect auth.py.")
    atomic_write_text(tmp_path / ".repobrain/map.md", "auth")
    atomic_write_text(tmp_path / "auth.py", "def login(): pass\n")

    with use_workspace_settings(tmp_path):
        result = await answer_from_documents(tmp_path, "Where is login?", _run_with_optional_stream)

    assert result.answer == "verified"
    assert len(requests_sent) == 3
    for url, body in requests_sent:
        assert url == f"{OPENAI_URL}/responses"
        assert body["model"] == "gpt-6-luna"
        assert body["store"] is False
        assert not body.get("previous_response_id")

    replay = [
        item
        for item in requests_sent[2][1]["input"]
        if item.get("type") in ("reasoning", "function_call", "function_call_output")
    ]
    assert [item["type"] for item in replay] == [
        "reasoning",
        "function_call",
        "function_call_output",
    ]
    assert {key: replay[0].get(key) for key in reasoning} == reasoning
    assert replay[1]["call_id"] == replay[2]["call_id"] == "call_1"
    assert replay[1]["name"] == _FUNCTION["name"]
    assert json.loads(replay[1]["arguments"]) == json.loads(_FUNCTION["arguments"])
    assert "def login()" in replay[2]["output"]
