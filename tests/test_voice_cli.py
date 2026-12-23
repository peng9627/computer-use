"""voice CLI：check / devices / listen --file 的 JSON 输出与退出码。"""

from __future__ import annotations

import json

import pytest

from say_pilot import mcp_server
from say_pilot.voice import __main__ as voice_cli
from say_pilot.voice import stt as voice_stt


def _run(capsys, argv):
    code = voice_cli.main(argv)
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def fake_wav(tmp_path):
    path = tmp_path / "speech.wav"
    path.write_bytes(b"not-real-wav")
    return path


@pytest.mark.parametrize("override", [None, "explicit"])
def test_auto_derives_listener_key_from_thread(monkeypatch, capsys, override):
    from say_pilot.voice import auto, session

    monkeypatch.setattr(auto, "run_auto", lambda thread, **options: {"ok": True, **options})
    args = ["auto", "--thread", "thread-A"]
    if override:
        args += ["--session-key", override]
    code, out = _run(capsys, args)
    assert code == 0
    assert out["session_key"] == (override or session.session_key_for("thread-A"))


@pytest.mark.parametrize("command", ["auto-stop", "auto-status"])
def test_auto_commands_select_same_thread(monkeypatch, capsys, command):
    from say_pilot.voice import auto, session

    def select(key, *, thread_id=None):
        return {"ok": True, "key": key, "thread": thread_id}

    monkeypatch.setattr(auto, "stop", select)
    monkeypatch.setattr(auto, "status", select)
    code, result = _run(capsys, [command, "--thread", "thread-A"])
    assert code == 0 and result["thread"] == "thread-A"
    assert result["key"] == session.session_key_for("thread-A")


def test_check_reports_components_without_leaking_keys(monkeypatch, capsys):
    monkeypatch.setenv("SAY_PILOT_STT_API_KEY", "stt-secret-456")
    monkeypatch.setenv("SAY_PILOT_TTS_VOICE", "Tingting")
    code, out = _run(capsys, ["check"])
    assert code == 0
    assert {"config", "stt", "tts", "microphone"} <= set(out)
    assert "llm" not in out
    blob = json.dumps(out)
    assert "stt-secret-456" not in blob
    assert out["stt"]["api_key_set"] is True
    assert out["tts"]["voice"] == "Tingting"


def test_devices_without_sounddevice(monkeypatch, capsys):
    monkeypatch.setattr(voice_cli, "sounddevice_available", lambda: False)
    code, out = _run(capsys, ["devices"])
    assert code == 0 and out["sounddevice"] is False and out["devices"] == []


def test_listen_file_without_execute_only_transcribes(monkeypatch, capsys, fake_wav):
    monkeypatch.setattr(voice_cli, "read_wav", lambda path: (b"\x00\x00" * 100, 16000))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: "向下滚动三行",
    )
    code, out = _run(capsys, ["listen", "--file", str(fake_wav)])
    assert code == 0
    assert out["transcript"] == "向下滚动三行"
    assert out["needs_model"] is True and out["matched"] is False
    assert out["ok"] is True


def test_bare_flags_default_to_listen_subcommand(monkeypatch, capsys, fake_wav):
    monkeypatch.setattr(voice_cli, "read_wav", lambda path: (b"\x00\x00" * 100, 16000))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: "scroll down",
    )
    code, out = _run(capsys, ["--file", str(fake_wav)])
    assert code == 0 and out["transcript"] == "scroll down"


def test_listen_file_execute_dispatches_quick(monkeypatch, capsys, fake_wav):
    monkeypatch.setattr(voice_cli, "read_wav", lambda path: (b"\x00\x00" * 100, 16000))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: "向下滚动三行",
    )
    seen = []

    class FakeCu:
        def quick(self, text, **kw):
            seen.append((text, kw))
            return {"matched": True, "ok": True, "action": "scroll", "value": "down:3"}

    monkeypatch.setattr(mcp_server, "SayPilot", FakeCu)
    code, out = _run(capsys, ["listen", "--file", str(fake_wav), "--execute"])
    assert code == 0 and out["matched"] is True and out["ok"] is True
    assert seen[0][0] == "向下滚动三行" and seen[0][1]["allow_risky"] is False


def test_listen_file_agent_handoff_when_quick_misses(monkeypatch, capsys, fake_wav):
    monkeypatch.setattr(voice_cli, "read_wav", lambda path: (b"\x00\x00" * 100, 16000))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: "帮我总结这个页面",
    )
    monkeypatch.setattr(mcp_server, "SayPilot", lambda: type("Cu", (), {
        "quick": lambda self, text, **kw: {"matched": False, "text": text},
    })())
    from say_pilot.agent import llm as llm_mod
    from say_pilot.agent import loop as loop_mod

    monkeypatch.setattr(llm_mod.LLMConfig, "configured", lambda self: True)

    class FakeAgent:
        def __init__(self, cu, max_rounds=12):
            self.cu = cu

        def run(self, text):
            return {"ok": True, "answer": f"已处理：{text}"}

    monkeypatch.setattr(loop_mod, "Agent", FakeAgent)
    code, out = _run(capsys, ["listen", "--file", str(fake_wav), "--agent"])
    assert code == 0
    assert out["agent"]["answer"] == "已处理：帮我总结这个页面"


def test_listen_file_agent_without_llm_config_reports_error(monkeypatch, capsys, fake_wav):
    monkeypatch.setattr(voice_cli, "read_wav", lambda path: (b"\x00\x00" * 100, 16000))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: "帮我总结这个页面",
    )
    monkeypatch.setattr(mcp_server, "SayPilot", lambda: type("Cu", (), {
        "quick": lambda self, text, **kw: {"matched": False, "text": text},
    })())
    from say_pilot.agent import llm as llm_mod

    monkeypatch.setattr(llm_mod.LLMConfig, "configured", lambda self: False)
    code, out = _run(capsys, ["listen", "--file", str(fake_wav), "--agent"])
    assert code == 1
    assert out["agent"]["error"] == "LLM_NOT_CONFIGURED"


def test_missing_wav_is_reported_as_json(capsys, tmp_path):
    code, out = _run(capsys, ["listen", "--file", str(tmp_path / "missing.wav")])
    assert code == 1 and out["ok"] is False and out["error"] == "MicError"


def test_widget_command_defaults_to_clipboard_only(monkeypatch, capsys):
    from say_pilot.voice import widget as widget_mod

    seen = {}

    class FakeWidget:
        def __init__(self, cu, **kwargs):
            seen.update(kwargs)

        def run(self):
            seen["ran"] = True

    monkeypatch.setattr(widget_mod, "FloatingVoiceWidget", FakeWidget)
    code, out = _run(capsys, ["widget", "--language", "zh"])
    assert code == 0 and out == {"ok": True, "widget": "closed"}
    assert seen["language"] == "zh"
    assert seen["execute"] is False
    assert seen["managed"] is False
    assert seen["ran"] is True


def test_widget_command_can_be_managed_by_mcp(monkeypatch, capsys):
    from say_pilot.voice import widget as widget_mod

    seen = {}

    class FakeWidget:
        def __init__(self, cu, **kwargs):
            seen.update(kwargs)

        def run(self):
            seen["ran"] = True

    monkeypatch.setattr(widget_mod, "FloatingVoiceWidget", FakeWidget)
    code, out = _run(capsys, ["widget", "--managed"])
    assert code == 0 and out["ok"] is True
    assert seen["managed"] is True
    assert seen["ran"] is True
