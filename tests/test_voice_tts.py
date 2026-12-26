"""TTS provider 配置与 OpenAI 兼容语音接口：请求、回退、打断与报错。"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

import pytest

from say_pilot.mcp_server import SayPilot
from say_pilot.plugin_config import ConfigError
from say_pilot.types import SayPilotError
from say_pilot.voice import echo, tts
from say_pilot.voice.tts import DEFAULT_BASE_URL, TtsConfig


_ENV_KEYS = (
    "SAY_PILOT_TTS_PROVIDER",
    "SAY_PILOT_TTS_VOICE",
    "SAY_PILOT_TTS_API_VOICE",
    "SAY_PILOT_TTS_BASE_URL",
    "SAY_PILOT_TTS_API_KEY",
    "SAY_PILOT_TTS_MODEL",
)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    for name in (*_ENV_KEYS, "SAY_PILOT_CONFIG"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "say-pilot.conf"
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    return path


class _FakeResponse:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def read(self, *_args) -> bytes:
        return self.body


def _install_mac_players(monkeypatch, *, say_code: int = 0, afplay_code: int = 0):
    calls: list[list[str]] = []

    class Proc:
        def __init__(self, code: int) -> None:
            self.code = code

        def poll(self) -> int:
            return self.code

    def which(name: str):
        return {"say": "/usr/bin/say", "afplay": "/usr/bin/afplay"}.get(name)

    def fake_popen(cmd, **kwargs):
        calls.append(list(cmd))
        return Proc(afplay_code if cmd[0] == "/usr/bin/afplay" else say_code)

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", which)
    monkeypatch.setattr(tts.subprocess, "Popen", fake_popen)
    return calls


def test_tts_config_defaults_to_system_and_exposes_api_fields(isolated_config, monkeypatch):
    cfg = TtsConfig.from_env()
    assert cfg.provider == "system"
    assert cfg.voice == ""
    assert cfg.base_url == DEFAULT_BASE_URL
    assert cfg.model == "tts-1"
    assert cfg.effective_api_voice() == "alloy"
    assert cfg.public_dict()["voice"] == "system-default"

    isolated_config.write_text(
        'SAY_PILOT_TTS_PROVIDER = "api"\n'
        'SAY_PILOT_TTS_BASE_URL = "http://127.0.0.1:9000/v1/"\n'
        'SAY_PILOT_TTS_API_KEY = "tts-test-secret"\n'
        'SAY_PILOT_TTS_MODEL = "my-tts"\n'
        'SAY_PILOT_TTS_VOICE = "alloy"\n',
        encoding="utf-8",
    )
    cfg = TtsConfig.from_env()
    assert cfg.provider == "api"
    assert cfg.base_url == "http://127.0.0.1:9000/v1/"
    assert cfg.api_key == "tts-test-secret"
    assert cfg.model == "my-tts"
    assert cfg.effective_api_voice() == "alloy"
    public = cfg.public_dict()
    assert public["api_key_set"] is True
    assert "tts-test-secret" not in json.dumps(public, ensure_ascii=False)

    monkeypatch.setenv("SAY_PILOT_TTS_MODEL", "tts-from-env")
    assert TtsConfig.from_env().model == "tts-from-env"
    assert TtsConfig.from_env(model="tts-from-arg").model == "tts-from-arg"


def test_tts_api_voice_precedence_avoids_mixing_system_voice_names(isolated_config):
    isolated_config.write_text(
        'SAY_PILOT_TTS_PROVIDER = "api"\n'
        'SAY_PILOT_TTS_VOICE = "shimmer"\n'
        'SAY_PILOT_TTS_API_VOICE = "nova"\n',
        encoding="utf-8",
    )
    assert TtsConfig.from_env().effective_api_voice() == "nova"

    isolated_config.write_text(
        'SAY_PILOT_TTS_PROVIDER = "api"\n'
        'SAY_PILOT_TTS_VOICE = "shimmer"\n',
        encoding="utf-8",
    )
    assert TtsConfig.from_env().effective_api_voice() == "shimmer"

    isolated_config.write_text(
        'SAY_PILOT_TTS_PROVIDER = "auto"\n'
        'SAY_PILOT_TTS_VOICE = "Tingting"\n',
        encoding="utf-8",
    )
    cfg = TtsConfig.from_env()
    assert cfg.effective_api_voice() == "alloy"
    assert cfg.public_dict()["voice"] == "Tingting"
    assert cfg.public_dict()["api_voice"] == "alloy"


def test_tts_provider_is_normalized_and_unknown_provider_rejected(
    isolated_config, monkeypatch
):
    monkeypatch.setenv("SAY_PILOT_TTS_PROVIDER", " AUTO ")
    assert TtsConfig.from_env().provider == "auto"

    monkeypatch.setenv("SAY_PILOT_TTS_PROVIDER", "secret-provider")
    with pytest.raises(ConfigError) as exc_info:
        TtsConfig.from_env()
    assert "system、api 或 auto" in (exc_info.value.hint or "")


def test_api_tts_posts_openai_compatible_request_and_plays_returned_wav(
    isolated_config, monkeypatch
):
    isolated_config.write_text(
        'SAY_PILOT_TTS_PROVIDER = "api"\n'
        'SAY_PILOT_TTS_BASE_URL = "http://127.0.0.1:9000/v1/"\n'
        'SAY_PILOT_TTS_API_KEY = "tts-test-key"\n'
        'SAY_PILOT_TTS_MODEL = "my-tts"\n',
        encoding="utf-8",
    )
    wav = b"RIFF" + b"\x00" * 40
    requests = []
    played: dict[str, object] = {}

    def fake_urlopen(request, timeout=None):
        requests.append((request, timeout))
        return _FakeResponse(wav)

    def which(name: str):
        return {"say": "/usr/bin/say", "afplay": "/usr/bin/afplay"}.get(name)

    class Proc:
        def poll(self) -> int:
            return 0

    def fake_popen(cmd, **kwargs):
        played["cmd"] = list(cmd)
        played["audio"] = Path(cmd[1]).read_bytes()
        return Proc()

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", which)
    monkeypatch.setattr(tts.subprocess, "Popen", fake_popen)

    assert tts.speak("你好") is True
    assert len(requests) == 1
    request, timeout = requests[0]
    assert request.full_url == "http://127.0.0.1:9000/v1/audio/speech"
    assert request.get_method() == "POST"
    headers = dict(request.header_items())
    assert headers.get("Content-type") == "application/json"
    assert headers.get("Authorization") == "Bearer tts-test-key"
    assert timeout == 30.0
    assert json.loads(request.data.decode("utf-8")) == {
        "model": "my-tts",
        "input": "你好",
        "voice": "alloy",
        "response_format": "wav",
    }
    cmd = played["cmd"]
    assert cmd[0] == "/usr/bin/afplay"
    assert played["audio"] == wav
    assert not Path(cmd[1]).exists()


def test_api_tts_without_key_omits_authorization_header(isolated_config, monkeypatch):
    isolated_config.write_text('SAY_PILOT_TTS_PROVIDER = "api"\n', encoding="utf-8")
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["headers"] = dict(request.header_items())
        return _FakeResponse(b"RIFF" + b"\x00" * 8)

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    _install_mac_players(monkeypatch)

    assert tts.speak("你好") is True
    assert "Authorization" not in seen["headers"]


@pytest.mark.parametrize("outcome", ["timeout", "interrupted", "ok"])
def test_waiting_for_tts_keeps_all_microphones_open(monkeypatch, outcome):
    calls = _install_mac_players(monkeypatch)

    def request(*args, **kwargs):
        assert echo.speaking_owner() == "alpha"
        assert not echo.is_speaking()
        assert not echo.is_speaking_for("alpha")
        assert not echo.should_suppress("beta")
        if outcome == "timeout":
            raise TimeoutError()
        if outcome == "interrupted":
            echo.interrupt("alpha")
        return _FakeResponse(b"RIFF")

    monkeypatch.setattr(tts.urllib.request, "urlopen", request)
    spoken = tts.speak("测试", config=TtsConfig(provider="api"), session_key="alpha")
    assert spoken == bool(calls) == (outcome == "ok")
    assert echo.is_speaking() == spoken
    assert echo.should_suppress("alpha") == spoken


@pytest.mark.parametrize("provider", ["auto", "api"])
def test_listener_interruption_can_arrive_before_echo_state(monkeypatch, provider):
    _install_mac_players(monkeypatch)
    monkeypatch.setenv("SAY_PILOT_TTS_PROVIDER", provider)
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: True)
    monkeypatch.setattr(tts.full_duplex, "request_speak", lambda *a, **kw: {
        "ok": False, "interrupted": True,
    })
    monkeypatch.setattr(tts.urllib.request, "urlopen", lambda *a, **kw: _FakeResponse(b"RIFF"))
    result = SayPilot(session_key="alpha").voice_speak("测试")
    assert result["ok"] and result["interrupted"] and not result["spoken"]
    assert result["tts"]["engine"] == ("system" if provider == "auto" else "api")
    assert not echo.is_speaking() and not tts.last_error


@pytest.mark.parametrize("provider", ["auto", "api"])
def test_late_reply_cannot_restart_speech_for_closed_row(monkeypatch, provider):
    from say_pilot.voice import registry

    registry.register("alpha", "thread-a", "项目")
    registry.mark_closed("alpha")
    monkeypatch.setenv("SAY_PILOT_TTS_PROVIDER", provider)
    calls = []
    monkeypatch.setattr(tts, "_speak_system", lambda *args, **kwargs: calls.append("system") or True)
    monkeypatch.setattr(tts, "_speak_api", lambda *args, **kwargs: calls.append("api") or True)
    result = SayPilot(session_key="alpha").voice_speak("刚刚完成的旧回复")
    assert not calls and result["interrupted"] and not result["spoken"]
    assert SayPilot(session_key="beta").voice_speak("仍然可以朗读")["spoken"]
    assert registry.register("alpha", "thread-a", "项目", reopen=True)
    assert SayPilot(session_key="alpha").voice_speak("新的回复")["spoken"]
    assert len(calls) == 2


def test_listener_disappears_before_playback_protects_direct_output(monkeypatch):
    _install_mac_players(monkeypatch)
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: True)
    monkeypatch.setattr(tts.full_duplex, "request_speak", lambda *a, **kw: None)
    launch = tts.subprocess.Popen

    def check_playback(cmd, **kwargs):
        direct = "-o" not in cmd
        assert echo.is_speaking() == direct
        assert echo.should_suppress("alpha") == direct
        return launch(cmd, **kwargs)

    monkeypatch.setattr(tts.subprocess, "Popen", check_playback)
    assert tts.speak("测试", session_key="alpha")
    assert echo.should_suppress("alpha")


def test_tts_unwritable_echo_state_does_not_play_or_raise(monkeypatch):
    def fail_write(*args):
        raise PermissionError("状态目录只读")

    monkeypatch.setattr(echo, "write_atomic", fail_write)
    monkeypatch.setattr(tts, "_speak_system", lambda *a, **kw: pytest.fail("不应直接外放"))
    monkeypatch.setattr(tts, "_speak_api", lambda *a, **kw: pytest.fail("不应请求 API"))
    assert not tts.speak("测试", config=TtsConfig(provider="auto"))
    assert "状态" in tts.last_error and "权限" in tts.last_error_hint


def test_auto_falls_back_to_api_when_system_tts_fails(isolated_config, monkeypatch):
    isolated_config.write_text('SAY_PILOT_TTS_PROVIDER = "auto"\n', encoding="utf-8")
    calls = _install_mac_players(monkeypatch, say_code=1)
    urls = []

    def fake_urlopen(request, timeout=None):
        assert not echo.is_speaking()
        urls.append(request.full_url)
        return _FakeResponse(b"RIFF" + b"\x00" * 8)

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)

    assert tts.speak("你好") is True
    assert [cmd[0] for cmd in calls] == ["/usr/bin/say", "/usr/bin/afplay"]
    assert urls == ["https://api.openai.com/v1/audio/speech"]
    assert tts.last_error == "" and tts.last_error_hint == ""


@pytest.mark.parametrize("error", ["HELPER_EXITED", "LISTENER_GONE", "PLAYBACK_TIMEOUT",
                                   "SPEAK_SEND_FAILED", "AUDIO_INPUT_STALLED"])
def test_auto_never_replays_an_accepted_request(monkeypatch, error):
    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: True)
    monkeypatch.setattr(tts, "_run_until_done", lambda *args, **kwargs: True)
    monkeypatch.setattr(tts.full_duplex, "request_speak", lambda *args, **kwargs: {
        "ok": False, "error": error, "message": "播放状态未知",
    })
    monkeypatch.setattr(tts, "_speak_api", lambda *args, **kwargs: pytest.fail("禁止重复播放"))
    assert tts.speak("只播放一次", config=TtsConfig(provider="auto")) is False
    assert tts.last_error == "播放状态未知"


def test_auto_can_switch_provider_before_playback(monkeypatch):
    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: True)
    monkeypatch.setattr(tts, "_run_until_done", lambda *args, **kwargs: False)
    monkeypatch.setattr(tts, "_speak_api", lambda *args, **kwargs: True)
    assert tts.speak("尚未播放", config=TtsConfig(provider="auto")) is True


def test_auto_reports_the_engine_voice_and_fallback_per_call(monkeypatch):
    monkeypatch.setenv("SAY_PILOT_TTS_PROVIDER", "auto")
    monkeypatch.setenv("SAY_PILOT_TTS_VOICE", "Tingting")
    monkeypatch.setenv("SAY_PILOT_TTS_API_VOICE", "nova")
    monkeypatch.setattr(tts.urllib.request, "urlopen", lambda *a, **kw: _FakeResponse(b"RIFF"))
    pilot = SayPilot(session_key="route")
    _install_mac_players(monkeypatch, say_code=1)
    remote = pilot.voice_speak("测试")["tts"]
    assert remote["provider"] == "auto" and remote["engine"] == "api"
    assert remote["voice"] == "nova" and remote["fallback_reason"]
    assert remote["elapsed_ms"] >= 0
    _install_mac_players(monkeypatch)
    local = pilot.voice_speak("测试")["tts"]
    assert local["provider"] == "auto" and local["engine"] == "system"
    assert local["voice"] == "Tingting" and not local.get("fallback_reason")
    assert TtsConfig.from_env().public_dict()["engine"] == "auto"


def test_auto_uses_system_tts_without_calling_api(isolated_config, monkeypatch):
    isolated_config.write_text('SAY_PILOT_TTS_PROVIDER = "auto"\n', encoding="utf-8")
    calls = _install_mac_players(monkeypatch, say_code=0)

    def fail_urlopen(*_args, **_kwargs):
        pytest.fail("系统 TTS 成功时不应调用语音接口")

    monkeypatch.setattr(tts.urllib.request, "urlopen", fail_urlopen)

    assert tts.speak("你好") is True
    assert [cmd[0] for cmd in calls] == ["/usr/bin/say"]


@pytest.mark.parametrize("platform", ["darwin", "win32"])
@pytest.mark.parametrize("failure", ["timeout", "exit"])
def test_auto_never_replays_a_running_system_player(monkeypatch, platform, failure):
    class Proc:
        polls = 0
        terminated = False

        def poll(self):
            self.polls += 1
            if self.terminated:
                return -15
            if self.polls > 1 and failure == "exit":
                return 1
            return None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout):
            return -15

    proc = Proc()
    monkeypatch.setattr(tts.sys, "platform", platform)
    monkeypatch.setattr(tts.shutil, "which", lambda name: name)
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: False)
    monkeypatch.setattr(tts.subprocess, "Popen", lambda *args, **kwargs: proc)
    monkeypatch.setattr(tts, "_SPEAK_TIMEOUT_SECONDS", 0 if failure == "timeout" else 60)
    monkeypatch.setattr(tts, "_speak_api", lambda *a, **kw: pytest.fail("禁止重复播报"))

    assert tts.speak("已经开始", config=TtsConfig(provider="auto")) is False
    assert proc.terminated == (failure == "timeout")
    assert ("超时" if failure == "timeout" else "退出") in tts.last_error


def test_auto_does_not_fall_back_after_user_interrupt(isolated_config, monkeypatch):
    isolated_config.write_text('SAY_PILOT_TTS_PROVIDER = "auto"\n', encoding="utf-8")
    state = {"terminated": False}

    class Proc:
        def poll(self):
            if state["terminated"]:
                return -15
            echo.interrupt()
            return None

        def terminate(self) -> None:
            state["terminated"] = True

        def wait(self, timeout=None) -> int:
            return -15

        def kill(self) -> None:
            state["terminated"] = True

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    monkeypatch.setattr(tts.subprocess, "Popen", lambda cmd, **kwargs: Proc())

    def fail_urlopen(*_args, **_kwargs):
        pytest.fail("用户打断后不应回退到 API")

    monkeypatch.setattr(tts.urllib.request, "urlopen", fail_urlopen)

    assert tts.speak("很长的一段回答") is False
    assert state["terminated"] is True
    assert echo.is_speaking() is False
    assert tts.last_error == ""


def test_api_tts_http_error_reports_actionable_error(isolated_config, monkeypatch):
    isolated_config.write_text(
        'SAY_PILOT_TTS_PROVIDER = "api"\n'
        'SAY_PILOT_TTS_API_KEY = "bad-key"\n',
        encoding="utf-8",
    )

    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":"invalid key"}')
        )

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)

    assert tts.speak("你好") is False
    assert "HTTP 401" in tts.last_error
    assert "invalid key" in tts.last_error
    assert "SAY_PILOT_TTS_API_KEY" in tts.last_error_hint


def test_api_tts_connection_error_reports_base_url_hint(isolated_config, monkeypatch):
    isolated_config.write_text('SAY_PILOT_TTS_PROVIDER = "api"\n', encoding="utf-8")

    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)

    assert tts.speak("你好") is False
    assert "连不上 TTS 服务" in tts.last_error
    assert "SAY_PILOT_TTS_BASE_URL" in tts.last_error_hint


def test_voice_speak_surfaces_api_error_detail(isolated_config, monkeypatch):
    isolated_config.write_text('SAY_PILOT_TTS_PROVIDER = "api"\n', encoding="utf-8")

    def fake_speak(text, *, voice=None):
        tts.last_error = "TTS 服务返回 HTTP 401：invalid key"
        tts.last_error_hint = "检查 SAY_PILOT_TTS_API_KEY 是否有效"
        return False

    monkeypatch.setattr(tts, "speak", fake_speak)
    with pytest.raises(SayPilotError) as exc_info:
        SayPilot().voice_speak("你好")
    assert "HTTP 401" in exc_info.value.message
    assert "SAY_PILOT_TTS_API_KEY" in (exc_info.value.hint or "")

