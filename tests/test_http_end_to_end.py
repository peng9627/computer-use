"""OpenAI 兼容模型与转写客户端：真实本地 HTTP 环回验证。"""

from __future__ import annotations

import base64
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from say_pilot.agent.llm import LLMConfig, LLMError, OpenAICompatibleClient
from say_pilot.voice.stt import SttConfig, TranscriptionClient


def _make_handler(requests: list[dict[str, object]], replies=None):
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
            elif replies is not None:
                response = {"choices": [{"message": replies[len(requests) - 1]}]}
                if len(requests) == 2:
                    response["usage"] = {"prompt_tokens": 350, "completion_tokens": 30,
                                         "total_tokens": 380, "other": "忽略"}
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
def _loopback_server(replies=None):
    requests: list[dict[str, object]] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(requests, replies))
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


@pytest.mark.parametrize("headers_sent", [False, True])
def test_voice_interrupt_closes_pending_agent_request(tmp_path, monkeypatch, headers_sent):
    from say_pilot.agent.loop import Agent
    from say_pilot.voice import barge_in

    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "say-pilot.conf"))
    waiting, disconnected = threading.Event(), threading.Event()
    barge_in.register_listener("alpha")

    class SlowServer(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            if headers_sent:
                self.send_response(200)
                self.send_header("Content-Length", "999")
                self.end_headers()
                self.wfile.write(b"{")
            waiting.set()
            self.connection.settimeout(3)
            try:
                if not self.connection.recv(1):
                    disconnected.set()
            except ConnectionResetError:
                disconnected.set()
            except TimeoutError:
                pass

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), SlowServer) as server:
        server_thread = threading.Thread(target=server.handle_request, daemon=True)
        server_thread.start()
        host, port = server.server_address
        client = OpenAICompatibleClient(LLMConfig(base_url=f"http://{host}:{port}", timeout_s=3))
        cu = SimpleNamespace(session_key="alpha", quick=lambda text: {"matched": False})
        results = []
        worker = threading.Thread(target=lambda: results.append(Agent(cu, client).run("测试")))
        worker.start()
        try:
            assert waiting.wait(3)
            barge_in.arm("beta")
            assert not disconnected.wait(0.1)
            barge_in.arm("alpha")
            barge_in.release("alpha")
            worker.join(timeout=0.7)
            assert not worker.is_alive()
            assert disconnected.wait(0.5)
            assert results[0]["error"] == "VOICE_INTERRUPTED"
            assert not results[0]["tool_calls"] and not barge_in.busy("alpha")
        finally:
            worker.join(timeout=4)
            server_thread.join(timeout=1)


def test_agent_posts_synthetic_image_in_only_one_http_request(tmp_path):
    from say_pilot.agent.loop import Agent
    from say_pilot.vision.capture import _pixel_bgra_to_png

    png = tmp_path / "synthetic.png"
    _pixel_bgra_to_png(12, 12, bytes(range(48)) * 12, png)
    cu = SimpleNamespace(
        quick=lambda text: {"matched": False},
        observe=lambda **kw: {"channel": "vision", "window_id": 9, "capture_id": "img1",
                              "image_path": str(png)},
        list_windows=lambda: [],
    )
    replies = [
        {"tool_calls": [{"id": "get", "type": "function", "function": {
            "name": "get_ui_tree", "arguments": '{"window_id":9,"force_vision":true}',
        }}]},
        {"tool_calls": [{"id": "list", "type": "function", "function": {
            "name": "list_windows", "arguments": "{}",
        }}]},
        {"content": "完成"},
    ]
    with _loopback_server(replies) as (base, requests):
        client = OpenAICompatibleClient(LLMConfig(base_url=base + "/v1", vision=True, timeout_s=5))
        out = Agent(cu, client).run("看图并检查窗口")

    assert out["ok"] and out["model_calls"] == len(requests) == 3
    assert out["model_usage"] == [{"round": 2, "prompt_tokens": 350, "completion_tokens": 30,
                                    "total_tokens": 380}]
    bodies = [request["body"] for request in requests]
    assert [b"data:image/png;base64," in body for body in bodies] == [False, True, False]
    parts = json.loads(bodies[1])["messages"][-1]["content"]
    assert base64.b64decode(parts[-1]["image_url"]["url"].split(",", 1)[1]) == png.read_bytes()
    assert all(b"synthetic.png" not in body for body in bodies)
    assert all(b"prompt_tokens" not in body for body in bodies)


@pytest.mark.parametrize("interruptible", [False, True])
def test_real_http_401_maps_to_actionable_api_key_error(interruptible):
    with _loopback_server() as (base, _requests):
        client = OpenAICompatibleClient(LLMConfig(
            base_url=base + "/v1/unauthorized", api_key="bad-key", model="third-party-model",
            timeout_s=5,
        ))
        with pytest.raises(LLMError) as exc_info:
            client.chat([{"role": "user", "content": "hi"}],
                        cancelled=(lambda: False) if interruptible else None)

    assert "401" in str(exc_info.value)
    assert "SAY_PILOT_LLM_API_KEY" in (exc_info.value.hint or "")
