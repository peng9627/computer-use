"""OpenAI 兼容客户端：配置解析、请求构造与错误提示。"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from computer_use.agent import llm as llm_mod
from computer_use.agent.llm import (
    DEFAULT_BASE_URL,
    LLMConfig,
    LLMError,
    OpenAICompatibleClient,
)


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "COMPUTER_USE_LLM_BASE_URL", "COMPUTER_USE_LLM_API_KEY", "COMPUTER_USE_LLM_MODEL",
        "COMPUTER_USE_LLM_TIMEOUT_S", "COMPUTER_USE_LLM_VISION", "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


def test_from_env_reads_third_party_endpoint(monkeypatch):
    monkeypatch.setenv("COMPUTER_USE_LLM_BASE_URL", "https://api.deepseek.com/v1/")
    monkeypatch.setenv("COMPUTER_USE_LLM_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("COMPUTER_USE_LLM_MODEL", "deepseek-chat")
    cfg = LLMConfig.from_env()
    assert cfg.base_url == "https://api.deepseek.com/v1"
    assert cfg.model == "deepseek-chat"
    assert cfg.configured() is True
    public = cfg.public_dict()
    assert public["api_key_set"] is True and "sk-test-not-real" not in json.dumps(public)


def test_openai_api_key_is_a_fallback_and_default_base_url():
    cfg = LLMConfig.from_env(api_key="")
    assert cfg.base_url == DEFAULT_BASE_URL
    # 空 key 且远端地址：不算可用
    assert cfg.configured() is False


def test_local_model_needs_no_api_key(monkeypatch):
    monkeypatch.setenv("COMPUTER_USE_LLM_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("COMPUTER_USE_LLM_MODEL", "qwen2.5:7b")
    cfg = LLMConfig.from_env()
    assert cfg.is_local() is True
    assert cfg.configured() is True
    assert cfg.public_dict()["api_key_set"] is False


def test_env_api_key_beats_openai_api_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "from-openai")
    monkeypatch.setenv("COMPUTER_USE_LLM_API_KEY", "from-computer-use")
    assert LLMConfig.from_env().api_key == "from-computer-use"
    monkeypatch.delenv("COMPUTER_USE_LLM_API_KEY")
    assert LLMConfig.from_env().api_key == "from-openai"


def test_vision_defaults_on_and_env_can_disable(monkeypatch):
    assert LLMConfig().vision is True
    assert LLMConfig.from_env().vision is True
    monkeypatch.setenv("COMPUTER_USE_LLM_VISION", "0")
    assert LLMConfig.from_env().vision is False


def test_chat_posts_openai_compatible_request(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        seen["body"] = json.loads(request.data.decode("utf-8"))
        seen["timeout"] = timeout
        return FakeResponse({"choices": [{"message": {
            "role": "assistant", "content": "好了", "tool_calls": [],
        }}]})

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    client = OpenAICompatibleClient(LLMConfig(
        base_url="https://api.moonshot.cn/v1", api_key="sk-test", model="kimi-k2",
    ))
    out = client.chat([{"role": "user", "content": "hi"}], tools=[{"type": "function"}])
    assert out["content"] == "好了" and out["tool_calls"] == []
    assert seen["url"] == "https://api.moonshot.cn/v1/chat/completions"
    assert seen["headers"]["authorization"] == "Bearer sk-test"
    assert seen["body"]["model"] == "kimi-k2"
    assert seen["body"]["tools"] and seen["body"]["tool_choice"] == "auto"


def test_chat_omits_authorization_for_local_without_key(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["headers"] = {k.lower() for k, _ in request.header_items()}
        return FakeResponse({"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    client = OpenAICompatibleClient(LLMConfig(
        base_url="http://127.0.0.1:11434/v1", api_key="", model="qwen",
    ))
    assert client.chat([{"role": "user", "content": "hi"}])["content"] == "ok"
    assert "authorization" not in seen["headers"]


def test_chat_joins_content_parts(monkeypatch):
    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", lambda *a, **kw: FakeResponse({
        "choices": [{"message": {"content": [
            {"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"},
        ]}}],
    }))
    out = OpenAICompatibleClient(LLMConfig()).chat([{"role": "user", "content": "x"}])
    assert out["content"] == "第一段第二段"


def test_http_401_mentions_api_key_not_login(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key")
        )

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LLMError) as e:
        OpenAICompatibleClient(LLMConfig(api_key="sk-test")).chat([])
    assert "401" in str(e.value)
    assert "COMPUTER_USE_LLM_API_KEY" in (e.value.hint or "")


def test_http_404_points_at_base_url_and_model(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LLMError) as e:
        OpenAICompatibleClient(LLMConfig(api_key="k")).chat([])
    assert "BASE_URL" in (e.value.hint or "") and "MODEL" in (e.value.hint or "")


def test_non_json_and_missing_choices_are_errors(monkeypatch):
    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", lambda *a, **kw: FakeResponse(b"<html>"))
    with pytest.raises(LLMError):
        OpenAICompatibleClient(LLMConfig(api_key="k")).chat([])

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", lambda *a, **kw: FakeResponse({"error": {"message": "boom"}}))
    with pytest.raises(LLMError) as e:
        OpenAICompatibleClient(LLMConfig(api_key="k")).chat([])
    assert "boom" in str(e.value)


def test_connection_error_has_actionable_hint(monkeypatch):
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(LLMError) as e:
        OpenAICompatibleClient(LLMConfig(api_key="k")).chat([])
    assert "COMPUTER_USE_LLM_BASE_URL" in (e.value.hint or "")
