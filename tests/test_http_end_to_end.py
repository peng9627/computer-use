"""OpenAI 兼容模型与转写客户端：真实本地 HTTP 环回验证。"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from computer_use.agent.llm import LLMConfig, LLMError, OpenAICompatibleClient
from computer_use.voice.stt import SttConfig, TranscriptionClient


def _make_handler(requests: list[dict[str, object]]):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            requests.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            })

            if self.path.endswith("/unauthorized/chat/completions"):
                payload = json.dumps({"error": {"message": "invalid key"}}).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path == "/v1/audio/transcriptions":
                response = {"text": "打开系统设置"}
            else:
                response = {"choices": [{"message": {
                    "role": "assistant",
                    "content": "已完成",
                    "tool_calls": [{"id": "call_1", "type": "function",
                                    "function": {"name": "list_windows", "arguments": "{}"}}],
                }}]}
            payload = json.dumps(response, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args) -> None:
            return

    return Handler


@contextmanager
def _loopback_server():
    requests: list[dict[str, object]] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(requests))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture(autouse=True)
def _bypass_proxy_for_loopback(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")


def test_transcription_sends_multipart_wav_over_real_http():
    with _loopback_server() as (base, requests):
        client = TranscriptionClient(SttConfig(
            base_url=base + "/v1", api_key="stt-test-key", model="whisper-test",
            language="zh", timeout_s=5,
        ))
        assert client.transcribe(b"\x00\x01" * 80, sample_rate=16000) == "打开系统设置"

    assert len(requests) == 1
    request = requests[0]
    assert request["path"] == "/v1/audio/transcriptions"
    headers = request["headers"]
    assert headers["authorization"] == "Bearer stt-test-key"
    assert headers["content-type"].startswith("multipart/form-data; boundary=")
    body = request["body"]
    assert b'name="model"' in body and b"whisper-test" in body
    assert b'name="language"' in body and b"zh" in body
    assert b'filename="audio.wav"' in body and b"RIFF" in body


def test_chat_sends_json_and_parses_tool_calls_over_real_http():
    with _loopback_server() as (base, requests):
        client = OpenAICompatibleClient(LLMConfig(
            base_url=base + "/v1", api_key="llm-test-key", model="third-party-model",
            timeout_s=5,
        ))
        messages = [{"role": "user", "content": "列出窗口"}]
        tools = [{"type": "function", "function": {"name": "list_windows"}}]
        result = client.chat(messages, tools=tools)

    assert result["content"] == "已完成"
    assert result["tool_calls"][0]["function"]["name"] == "list_windows"
    assert len(requests) == 1
    request = requests[0]
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"]["authorization"] == "Bearer llm-test-key"
    payload = json.loads(request["body"].decode("utf-8"))
    assert payload["model"] == "third-party-model"
    assert payload["messages"] == messages
    assert payload["tools"] == tools and payload["tool_choice"] == "auto"


def test_real_http_401_maps_to_actionable_api_key_error():
    with _loopback_server() as (base, _requests):
        client = OpenAICompatibleClient(LLMConfig(
            base_url=base + "/v1/unauthorized", api_key="bad-key", model="third-party-model",
            timeout_s=5,
        ))
        with pytest.raises(LLMError) as exc_info:
            client.chat([{"role": "user", "content": "hi"}])

    assert "401" in str(exc_info.value)
    assert "COMPUTER_USE_LLM_API_KEY" in (exc_info.value.hint or "")
