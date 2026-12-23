"""MCP voice_listen：录音 → 转写 → 本地快命令的接线与错误映射。"""

from __future__ import annotations

import pytest

from computer_use.mcp_server import ComputerUse
from computer_use.types import ComputerUseError, ErrorCode
from computer_use.voice import capture as voice_capture
from computer_use.voice import stt as voice_stt
from computer_use.voice import tts as voice_tts


def _patch_mic(monkeypatch, pcm: bytes = b"\x01\x00" * 1600):
    seen = {}

    def fake_record(detector, *, sample_rate=16000, device=None, on_pause=None, **_kwargs):
        seen["device"] = device
        return pcm, "silence"

    monkeypatch.setattr(voice_capture, "record_utterance", fake_record)
    return seen


def _patch_transcript(monkeypatch, text: str):
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: text,
    )


def test_voice_listen_transcribes_and_runs_quick(monkeypatch):
    cu = ComputerUse()
    _patch_mic(monkeypatch)
    _patch_transcript(monkeypatch, "向下滚动三行")
    quick_calls = []

    def fake_quick(text, **kw):
        quick_calls.append((text, kw))
        return {"matched": True, "ok": True, "action": "scroll", "value": "down:3"}

    monkeypatch.setattr(cu, "quick", fake_quick)
    out = cu.voice_listen(max_seconds=5, language="zh")
    assert out["transcript"] == "向下滚动三行"
    assert out["matched"] is True and out["ok"] is True
    assert quick_calls[0][0] == "向下滚动三行"
    assert quick_calls[0][1]["allow_risky"] is False


def test_voice_listen_unmatched_marks_needs_model(monkeypatch):
    cu = ComputerUse()
    _patch_mic(monkeypatch)
    _patch_transcript(monkeypatch, "帮我整理一下这周的会议纪要")
    monkeypatch.setattr(cu, "quick", lambda text, **kw: {"matched": False, "text": text})
    out = cu.voice_listen()
    assert out["matched"] is False and out["needs_model"] is True
    assert out["transcript"] == "帮我整理一下这周的会议纪要"


def test_voice_listen_execute_false_only_transcribes(monkeypatch):
    cu = ComputerUse()
    _patch_mic(monkeypatch)
    _patch_transcript(monkeypatch, "scroll down")
    monkeypatch.setattr(cu, "quick", lambda *a, **k: pytest.fail("不应执行动作"))
    out = cu.voice_listen(execute=False)
    assert out["ok"] is True and out["transcript"] == "scroll down"
    assert out["needs_model"] is True


def test_voice_listen_missing_dependency_is_platform_unsupported(monkeypatch):
    cu = ComputerUse()

    def no_mic(*a, **kw):
        raise voice_capture.MicError("未安装 sounddevice，无法实时录音", "pip install sounddevice")

    monkeypatch.setattr(voice_capture, "record_utterance", no_mic)
    with pytest.raises(ComputerUseError) as e:
        cu.voice_listen()
    assert e.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert "sounddevice" in (e.value.hint or "")


def test_voice_listen_stt_failure_keeps_hint(monkeypatch):
    cu = ComputerUse()
    _patch_mic(monkeypatch)

    def broken(self, *a, **kw):
        raise voice_stt.SttError("连不上转写服务", "检查 COMPUTER_USE_STT_BASE_URL")

    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", broken)
    with pytest.raises(ComputerUseError) as e:
        cu.voice_listen()
    assert e.value.code is ErrorCode.INTERNAL
    assert "COMPUTER_USE_STT_BASE_URL" in (e.value.hint or "")


def test_voice_listen_silence_returns_no_speech(monkeypatch):
    cu = ComputerUse()
    _patch_mic(monkeypatch, pcm=b"")
    out = cu.voice_listen()
    assert out["ok"] is False and out["error"] == "NO_SPEECH"


def test_voice_listen_bad_plugin_config_is_a_structured_mcp_error(monkeypatch, tmp_path):
    path = tmp_path / "computer-use-mcp.conf"
    path.write_text("not valid toml ===", encoding="utf-8")
    monkeypatch.setenv("COMPUTER_USE_CONFIG", str(path))

    with pytest.raises(ComputerUseError) as exc_info:
        ComputerUse().voice_listen()
    assert exc_info.value.code is ErrorCode.INTERNAL
    assert str(path) in exc_info.value.message
    assert "语法" in (exc_info.value.hint or "")


def test_voice_speak_uses_tts_config(monkeypatch, tmp_path):
    path = tmp_path / "computer-use-mcp.conf"
    path.write_text('COMPUTER_USE_TTS_VOICE = "Tingting"\n', encoding="utf-8")
    monkeypatch.setenv("COMPUTER_USE_CONFIG", str(path))
    seen = {}

    def fake_speak(text, *, voice=None):
        seen["text"] = text
        seen["voice"] = voice
        return True

    monkeypatch.setattr(voice_tts, "speak", fake_speak)
    out = ComputerUse().voice_speak("  你好，世界  ")
    assert out["ok"] is True and out["spoken"] is True
    assert out["tts"]["voice"] == "Tingting"
    assert seen == {"text": "你好，世界", "voice": "Tingting"}


def test_voice_speak_rejects_empty_text():
    with pytest.raises(ComputerUseError) as exc_info:
        ComputerUse().voice_speak("   ")
    assert exc_info.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_voice_speak_failure_has_actionable_hint(monkeypatch):
    monkeypatch.setattr(voice_tts, "speak", lambda text, *, voice=None: False)
    with pytest.raises(ComputerUseError) as exc_info:
        ComputerUse().voice_speak("你好")
    assert exc_info.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert "COMPUTER_USE_TTS_VOICE" in (exc_info.value.hint or "")


def test_voice_speak_reports_user_interrupt_as_ok(monkeypatch):
    from computer_use.voice import echo

    def fake_speak(text, *, voice=None):
        echo.interrupt()
        return False

    monkeypatch.setattr(voice_tts, "speak", fake_speak)
    out = ComputerUse().voice_speak("很长的一段回答")
    assert out["ok"] is True
    assert out["spoken"] is False
    assert out["interrupted"] is True


def test_voice_speak_bad_plugin_config_is_structured(monkeypatch, tmp_path):
    path = tmp_path / "computer-use-mcp.conf"
    path.write_text("not valid toml ===", encoding="utf-8")
    monkeypatch.setenv("COMPUTER_USE_CONFIG", str(path))
    with pytest.raises(ComputerUseError) as exc_info:
        ComputerUse().voice_speak("你好")
    assert exc_info.value.code is ErrorCode.INTERNAL
    assert "语法" in (exc_info.value.hint or "")
