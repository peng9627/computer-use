"""复现插话发生在查找窗口、批次步骤或两次轮询之间的情况。"""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from say_pilot import mcp_server
from say_pilot.mcp_server import SayPilot
from say_pilot.types import ErrorCode, Rect, SayPilotError
from say_pilot.voice import barge_in


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "say-pilot.conf"))
    return SayPilot(session_key="alpha")


def test_quick_cancels_before_dispatch_if_interrupted_during_lookup(pilot, monkeypatch):
    def lookup(pid, window_id):
        barge_in.arm(pilot.session_key)
        return SimpleNamespace(pid=42, window_id=7, bounds=Rect(0, 0, 400, 300))

    dispatch = Mock(return_value=Mock(ok=True))
    monkeypatch.setattr(pilot, "_quick_window", lookup)
    monkeypatch.setattr(pilot.dispatcher, "dispatch", dispatch)

    with pytest.raises(SayPilotError) as caught:
        pilot.quick("向下滚动三行")
    assert caught.value.code is ErrorCode.VOICE_INTERRUPTED
    dispatch.assert_not_called()


def test_release_does_not_resume_interrupted_batch(pilot, monkeypatch):
    executed = []

    def quick(text, **kwargs):
        executed.append(text)
        if len(executed) == 1:
            barge_in.arm(pilot.session_key)
            barge_in.release(pilot.session_key)
        return {"matched": True, "ok": True}

    monkeypatch.setattr(pilot, "quick", quick)
    result = pilot.act_sequence([{"text": "第一步"}, {"text": "第二步"}], stop_on_error=False)

    assert executed == ["第一步"]
    assert result["executed"] == 1 and result["stopped_early"]
    assert result["interrupted"] and result["error"] == "VOICE_INTERRUPTED"


def test_wait_change_cancels_if_interrupt_clears_between_polls(pilot, monkeypatch):
    checks = []

    def wait(pid, *, timeout, notifications, abort_check):
        checks.append(abort_check())
        barge_in.arm(pilot.session_key)
        barge_in.release(pilot.session_key)
        checks.append(abort_check())
        return {"changes": []}

    monkeypatch.setattr(mcp_server.ax_observer, "wait_change", wait)
    with pytest.raises(SayPilotError) as caught:
        pilot.wait_change(pid=42)
    assert caught.value.code is ErrorCode.VOICE_INTERRUPTED
    assert checks == [False, True]


def test_keyboard_stops_between_keys_and_releases_modifiers(pilot, monkeypatch):
    from say_pilot.vision import coords

    events = []
    quartz = Mock()
    quartz.CGEventCreateKeyboardEvent.side_effect = lambda _, code, down: (code, down)

    def post(_, event):
        events.append(event)
        if len(events) == 2:
            barge_in.arm("alpha")

    quartz.CGEventPost.side_effect = post
    monkeypatch.setattr(pilot, "_quick_window", lambda *args: SimpleNamespace(
        pid=42, window_id=7, bounds=Rect(0, 0, 400, 300),
    ))
    def dispatch(*args, **kwargs):
        coords._mac_key_combo(quartz, ["a", "b"], "cmd")
        return Mock(ok=True)

    monkeypatch.setattr(pilot.dispatcher, "dispatch", dispatch)
    with pytest.raises(SayPilotError, match="插话"):
        pilot.quick("向下滚动三行")
    assert events == [(55, True), (0, True), (0, False), (55, False)]


def test_new_interrupt_survives_old_delivery(pilot):
    first = barge_in.arm("alpha")
    barge_in.arm("alpha")
    assert not barge_in.release("alpha", generation=first)
    assert barge_in.active("alpha")


@pytest.mark.skipif(os.name != "posix", reason="全双工监听使用 POSIX 文件锁")
def test_busy_tracks_nested_tasks_and_session(pilot):
    barge_in.register_listener("alpha")
    assert not barge_in.busy("alpha")
    with barge_in.task("alpha"):
        assert barge_in.busy("alpha") and not barge_in.busy("beta")
        barge_in.arm("alpha")
        barge_in.release("alpha")
        with barge_in.task("alpha"):
            assert barge_in.cancelled()
    assert not barge_in.busy("alpha")
    with barge_in.task("alpha"):
        assert not barge_in.cancelled()


@pytest.mark.parametrize("action", ["drag", "scroll"])
def test_interrupted_gesture_ends_without_moving_to_target(pilot, monkeypatch, action):
    from say_pilot.vision import coords
    from say_pilot.types import Point

    events = []
    quartz = Mock()
    quartz.CGEventCreateMouseEvent.side_effect = lambda _, kind, pos, btn: (kind, pos)
    monkeypatch.setattr(coords, "_Quartz", lambda: quartz)
    monkeypatch.setattr(coords, "move", lambda point: None)
    monkeypatch.setattr(coords, "_make_scroll_event", lambda _, dy, dx, phase: (phase, dy))

    def post(_, event):
        events.append(event)
        if event[0] in ("began", quartz.kCGEventLeftMouseDragged):
            barge_in.arm("alpha")

    quartz.CGEventPost.side_effect = post
    with barge_in.task("alpha"), pytest.raises(SayPilotError, match="插话"):
        if action == "drag":
            coords._mac_drag(Point(0, 0), Point(100, 50))
        else:
            coords._mac_scroll(Point(0, 0), dy=1, lines=10)
    if action == "drag":
        assert len(events) == 3
        assert events[-1] == (quartz.kCGEventLeftMouseUp, events[1][1])
        assert events[-1][1] != (100, 50)
    else:
        assert len(events) == 2 and events[-1] == ("ended", 0)


def test_transcription_cannot_dispatch_after_new_interruption(pilot, monkeypatch):
    from say_pilot.voice.pipeline import process_pcm

    def transcribe(pcm):
        barge_in.arm("alpha")
        return "点右边"

    monkeypatch.setattr(pilot, "quick", Mock())
    result = process_pcm(pilot, SimpleNamespace(transcribe=transcribe), b"pcm", session_key="alpha")
    assert result["error"] == "VOICE_INTERRUPTED"
    pilot.quick.assert_not_called()
    assert barge_in.active("alpha")


def test_agent_discards_reply_after_interruption_during_model_call(pilot, monkeypatch):
    from say_pilot.agent.loop import Agent

    def chat(*args, **kwargs):
        barge_in.arm("alpha")
        barge_in.release("alpha")
        return {"content": "旧结果", "tool_calls": []}

    monkeypatch.setattr(pilot, "quick", lambda *args, **kwargs: {"matched": False})
    result = Agent(pilot, SimpleNamespace(chat=chat)).run("接着做")
    assert not result["ok"] and result["error"] == "VOICE_INTERRUPTED"
