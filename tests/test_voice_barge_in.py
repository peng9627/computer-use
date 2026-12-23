"""语音插话取消状态：阻止旧任务动作，并在新指令进入后恢复。"""

from __future__ import annotations

import time
import threading

import pytest

from say_pilot import mcp_server
from say_pilot.mcp_server import SayPilot
from say_pilot.types import ErrorCode, SayPilotError
from say_pilot.voice import barge_in, echo, inbox, tts
from say_pilot.voice.full_duplex import FullDuplexListener
from say_pilot.voice.pipeline import process_pcm


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "say-pilot.conf"))


def test_barge_in_state_is_session_scoped_and_expires():
    started = time.time()
    barge_in.arm("alpha", ts=started)
    assert barge_in.active("alpha", now=started + 1) is True
    assert barge_in.active("beta", now=started + 1) is False
    assert barge_in.active("alpha", now=started + barge_in.TTL_SECONDS + 1) is False

    barge_in.release("alpha")
    assert barge_in.active("alpha") is False


def test_barge_in_blocks_desktop_actions_until_released():
    cu = SayPilot(session_key="alpha")
    cu.dispatcher.act = lambda *args, **kwargs: pytest.fail("打断后不应执行旧动作")
    barge_in.arm("alpha")
    try:
        with pytest.raises(SayPilotError) as exc_info:
            cu.act("e1", "press")
        assert exc_info.value.code is ErrorCode.VOICE_INTERRUPTED
        with pytest.raises(SayPilotError) as exc_info:
            cu.quick("向下滚动三行")
        assert exc_info.value.code is ErrorCode.VOICE_INTERRUPTED
    finally:
        barge_in.release("alpha")


def test_act_sequence_stops_between_steps_when_user_barges_in(monkeypatch):
    cu = SayPilot(session_key="alpha")
    executed: list[str] = []

    def fake_quick(text, **kwargs):
        executed.append(text)
        barge_in.arm("alpha")
        return {"matched": True, "ok": True}

    monkeypatch.setattr(cu, "quick", fake_quick)
    monkeypatch.setattr(cu, "observe", lambda **kwargs: pytest.fail("打断后不应再取快照"))
    try:
        out = cu.act_sequence(
            [{"text": "第一步"}, {"text": "第二步"}], observe_window_id=7,
        )
    finally:
        barge_in.release("alpha")
    assert executed == ["第一步"]
    assert out["interrupted"] is True
    assert out["error"] == "VOICE_INTERRUPTED"
    assert out["executed"] == 1 and out["stopped_early"] is True
    assert "snapshot" not in out


def test_only_voice_confirmation_arms_cancel_state():
    listener = FullDuplexListener(session_key="alpha")
    listener._barge_in()
    assert barge_in.active("alpha") is False
    listener._barge_in(from_voice=True)
    assert barge_in.active("alpha") is True
    barge_in.release("alpha")


@pytest.mark.parametrize("module", [barge_in, echo])
def test_state_write_failure_still_stops_native_playback(monkeypatch, module):
    commands = []
    listener = FullDuplexListener(session_key="alpha")
    listener._handle_event({"event": "playback_started", "id": "reply"})

    def fail_write(*args):
        assert commands == [{"cmd": "interrupt"}]
        raise PermissionError("状态目录只读")

    monkeypatch.setattr(listener, "_send_command_locked", lambda cmd: commands.append(cmd) or True)
    monkeypatch.setattr(module, "write_atomic", fail_write)
    listener._barge_in(from_voice=True)
    assert listener.error and "状态" in listener.error
    assert not listener.playing
    listener.stop()


def test_release_reports_failure_without_leaving_stop_unfinished(monkeypatch):
    listener = FullDuplexListener(session_key="alpha")
    listener._barge_in(from_voice=True)

    def fail_write(*args):
        raise PermissionError("状态目录只读")

    monkeypatch.setattr(barge_in, "write_atomic", fail_write)
    assert not barge_in.release("alpha", generation=barge_in.generation("alpha"))
    listener.stop()
    assert barge_in.active("alpha")


def test_default_session_releases_only_the_matching_utterance():
    class Session:
        def transcribe(self, pcm):
            return "换一个"

    version = barge_in.arm()
    result = process_pcm(object(), Session(), b"pcm", execute=False, generation=version)
    assert result["ok"] and not barge_in.active()


def test_voice_speak_reports_voice_barge_in(monkeypatch):
    def fake_speak(text, *, voice=None):
        barge_in.arm("alpha")
        echo.interrupt()
        return False

    monkeypatch.setattr(tts, "speak", fake_speak)
    out = SayPilot(session_key="alpha").voice_speak("一段正在朗读的回答")
    assert out["ok"] is True
    assert out["interrupted"] is True and out["barge_in"] is True
    assert "等待" in out["hint"]


def test_voice_speak_does_not_start_after_barge_in(monkeypatch):
    monkeypatch.setattr(tts, "speak", lambda *args, **kwargs: pytest.fail("不应重新开始朗读"))
    barge_in.arm("alpha")
    with pytest.raises(SayPilotError) as exc_info:
        SayPilot(session_key="alpha").voice_speak("旧回答的下一段")
    assert exc_info.value.code is ErrorCode.VOICE_INTERRUPTED


def test_empty_transcript_does_not_release_barge_in():
    class Session:
        def transcribe(self, pcm):
            return "   "

    barge_in.arm("alpha")
    out = process_pcm(
        object(), Session(), b"pcm", execute=False, session_key="alpha",
    )
    assert out["transcript"] == "   "
    assert barge_in.active("alpha") is True


def test_widget_defers_release_until_voice_next_delivers_transcript(monkeypatch):
    from say_pilot.voice import widget as widget_mod
    from say_pilot.voice.widget import VoiceLoop

    delivered = threading.Event()
    calls = []

    def fake_listen(cu, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"ok": True, "transcript": "重新点左边那个"}
        kwargs["stop_event"].wait(2)
        return {"ok": False, "error": "CANCELLED", "cancelled": True}

    monkeypatch.setattr(widget_mod, "listen_once", fake_listen)
    barge_in.arm("alpha")
    loop = VoiceLoop(
        object(), execute=False, session_key="alpha",
        on_event=lambda event: delivered.set(),
    )
    try:
        assert loop.start() is True
        assert delivered.wait(2)
        assert calls[0]["release_barge_in"] is False
        assert barge_in.active("alpha") is True

        out = SayPilot(session_key="alpha").voice_next(wait_seconds=0)
        assert out["ok"] is True and out["transcript"] == "重新点左边那个"
        assert barge_in.active("alpha") is False
    finally:
        loop.stop()
        loop.wait(2)
        barge_in.release("alpha")


def test_wait_change_stops_promptly_when_barge_in_arms(monkeypatch):
    seen = {}

    def fake_wait_change(pid, *, timeout, notifications, abort_check):
        seen["before"] = abort_check()
        barge_in.arm("alpha")
        seen["after"] = abort_check()
        return {"changes": []}

    monkeypatch.setattr(mcp_server.ax_observer, "wait_change", fake_wait_change)
    with pytest.raises(SayPilotError) as exc_info:
        SayPilot(session_key="alpha").wait_change(pid=42, timeout=10)
    assert seen == {"before": False, "after": True}
    assert exc_info.value.code is ErrorCode.VOICE_INTERRUPTED

