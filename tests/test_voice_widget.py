"""悬浮语音按钮的后台循环与暂停语义。"""

from __future__ import annotations

import queue
import threading
from unittest.mock import Mock

import pytest

from say_pilot.voice import capture as voice_capture
from say_pilot.voice import inbox
from say_pilot.voice.pipeline import listen_once
from say_pilot.voice.widget import VoiceLoop


def test_voice_loop_emits_transcript_and_stops_cleanly():
    events = []
    first = threading.Event()
    calls = []

    def fake_listen(cu, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"ok": True, "matched": False, "transcript": "你好"}
        kwargs["stop_event"].wait(2)
        return {"ok": False, "error": "CANCELLED", "cancelled": True}

    def on_event(event):
        events.append(event)
        if event["type"] == "transcript":
            first.set()

    loop = VoiceLoop(object(), on_event=on_event, listen_fn=fake_listen)
    assert loop.start() is True
    assert first.wait(2)
    loop.stop()
    loop.wait(2)

    assert events[0]["result"]["transcript"] == "你好"
    assert loop.running is False
    assert calls[0]["execute"] is False
    assert calls[0]["allow_risky"] is False

    events = inbox.read_events()
    assert events[0]["type"] == "session_start"
    assert any(
        event["type"] == "transcript" and event["text"] == "你好"
        for event in events
    )
    assert events[-1]["type"] == "session_paused"


def test_listen_once_does_not_transcribe_when_cancelled(monkeypatch):
    session = type("Session", (), {
        "sample_rate": 16000,
        "new_detector": lambda self, **kwargs: object(),
        "on_pause": staticmethod(lambda _pcm: None),
    })()
    monkeypatch.setattr(
        voice_capture, "record_utterance",
        lambda *args, **kwargs: (b"", "cancelled"),
    )

    out = listen_once(object(), session=session, stop_event=threading.Event())

    assert out == {"ok": False, "error": "CANCELLED", "cancelled": True, "reason": "cancelled"}


@pytest.mark.parametrize("stage", ["warm_up", "prepare_helper"])
def test_pause_during_setup_does_not_start_microphone(monkeypatch, stage):
    from say_pilot.voice import full_duplex, stt

    preparing, resume = threading.Event(), threading.Event()
    launch = Mock(side_effect=AssertionError("暂停后不得启动采集进程"))

    def delay():
        preparing.set()
        resume.wait(2)
        return "offline-helper"

    monkeypatch.setattr(stt.TranscriptionClient, "warm_up", lambda self: delay() if stage == "warm_up" else None)
    monkeypatch.setattr(full_duplex.macos_audio, "ensure_helper", delay)
    monkeypatch.setattr(full_duplex.sys, "platform", "darwin")
    monkeypatch.setattr(full_duplex.subprocess, "Popen", launch)
    loop = VoiceLoop(Mock(), full_duplex=True)
    try:
        assert loop.start() and preparing.wait(2)
        loop.stop()
    finally:
        resume.set()
        loop.wait(2)
    assert launch.call_count == 0


@pytest.mark.parametrize("duplex", [False, True])
def test_pause_during_transcription_stops_capture_and_prevents_dispatch(monkeypatch, duplex):
    from say_pilot.voice import full_duplex, pipeline, stt

    transcribing, resume = threading.Event(), threading.Event()
    listener = Mock()
    listener.next_utterance.return_value = {"pcm": b"test"}
    monkeypatch.setattr(full_duplex, "FullDuplexListener", lambda **kwargs: listener)
    monkeypatch.setattr(pipeline.VoiceSession, "next_recording", lambda *args, **kwargs: (b"test", "silence"))
    monkeypatch.setenv("SAY_PILOT_STT_PROVIDER", "api")

    def transcribe(*args):
        transcribing.set()
        resume.wait(2)
        return "向下滚动"

    monkeypatch.setattr(stt.TranscriptionClient, "transcribe", transcribe)
    pilot = Mock()
    loop = VoiceLoop(pilot, execute=True, full_duplex=duplex)
    try:
        assert loop.start() and transcribing.wait(2)
        loop.stop()
        if duplex:
            listener.request_stop.assert_called_once()
    finally:
        resume.set()
        loop.wait(2)
    pilot.quick.assert_not_called()
    assert not any(event["type"] == "transcript" for event in inbox.read_events())


def test_widget_close_also_stops_auto_listening(monkeypatch):
    from say_pilot.voice import auto as voice_auto
    from say_pilot.voice.widget import FloatingVoiceWidget

    called = []
    monkeypatch.setattr("say_pilot.voice.full_duplex.interrupt_all_listeners", lambda: called.append("tts"))
    monkeypatch.setattr(
        voice_auto, "stop_all",
        lambda: called.append("auto") or {"ok": True, "stopped": True},
    )

    widget = FloatingVoiceWidget.__new__(FloatingVoiceWidget)
    widget._closed = False
    widget.loop = type("Loop", (), {"stop": lambda self: called.append("loop")})()
    widget.root = type("Root", (), {"destroy": lambda self: called.append("root")})()
    widget.tk = type("Tk", (), {"TclError": Exception})()
    widget.close()

    assert "loop" in called
    assert "auto" in called
    assert "tts" in called


def test_widget_silent_close_only_stops_own_session(monkeypatch):
    from say_pilot.voice import auto as voice_auto
    from say_pilot.voice.widget import FloatingVoiceWidget

    called = []
    interrupt = Mock()
    monkeypatch.setattr("say_pilot.voice.full_duplex.interrupt_listener", interrupt)
    monkeypatch.setattr(
        voice_auto, "stop",
        lambda key=None: called.append(key) or {"ok": True, "stopped": True},
    )
    monkeypatch.setattr(
        voice_auto, "stop_all",
        lambda: called.append("all") or {"ok": True},
    )

    widget = FloatingVoiceWidget.__new__(FloatingVoiceWidget)
    widget._closed = False
    widget.session_key = "alpha"
    widget.loop = type("Loop", (), {"stop": lambda self: None})()
    widget.root = type("Root", (), {"destroy": lambda self: None})()
    widget.tk = type("Tk", (), {"TclError": Exception})()
    widget.close(broadcast=False)

    assert called == ["alpha"]
    interrupt.assert_called_once_with("alpha")


def test_voice_loop_writes_session_scoped_inbox():
    calls = []

    def fake_listen(cu, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"ok": True, "transcript": "你好"}
        kwargs["stop_event"].wait(2)
        return {"ok": False, "error": "CANCELLED", "cancelled": True}

    loop = VoiceLoop(
        object(), session_key="alpha", listen_fn=fake_listen,
    )
    assert loop.start() is True
    loop.wait(2)

    assert inbox.read_events(session_key="alpha")[1]["text"] == "你好"
    assert inbox.read_events(session_key="beta") == []


def test_widget_refresh_auto_reflects_session_daemon(monkeypatch):
    from say_pilot.voice import auto as voice_auto
    from say_pilot.voice.widget import FloatingVoiceWidget

    class Var:
        def __init__(self, value: str = "") -> None:
            self.value = value

        def get(self) -> str:
            return self.value

        def set(self, value: str) -> None:
            self.value = value

    widget = FloatingVoiceWidget.__new__(FloatingVoiceWidget)
    widget.session_key = "alpha"
    widget._auto_active = False
    widget._auto_mode = False
    widget._auto_unavailable = False
    widget._listening = False
    widget.button_var = Var("开始监听")
    widget.status_var = Var("")
    widget._style_button = lambda **kwargs: None

    monkeypatch.setattr(voice_auto, "status", lambda key=None: {"running": True})
    widget._refresh_auto()
    assert widget._auto_active is True
    assert widget.button_var.get() == "暂停监听"

    monkeypatch.setattr(voice_auto, "status", lambda key=None: {"running": False})
    widget._refresh_auto()
    assert widget._auto_active is False
    assert widget.button_var.get() == "开始监听"


def test_widget_poll_stops_local_listening_on_global_close_marker():
    from say_pilot.voice.widget import FloatingVoiceWidget

    class Var:
        def __init__(self, value: str = "") -> None:
            self.value = value

        def set(self, value: str) -> None:
            self.value = value

    widget = FloatingVoiceWidget.__new__(FloatingVoiceWidget)
    widget._parent_gone = threading.Event()
    widget._poll_count = 19
    widget._listening = True
    widget._auto_active = False
    widget._stop_marker_seen = 1.0
    widget._read_stop_marker = lambda: 2.0
    widget.loop = type("Loop", (), {"stop": lambda self: None})()
    widget.button_var = Var("暂停监听")
    widget.status_var = Var("")
    widget._style_button = lambda **kwargs: None
    widget.events = queue.Queue()
    widget.root = type("Root", (), {"after": lambda self, *args: None})()

    widget._poll()

    assert widget._listening is False
    assert widget._stop_marker_seen == 2.0
    assert widget.button_var.value == "开始监听"
    assert "其他会话关闭了窗口" in widget.status_var.value


@pytest.fixture
def two_sessions(monkeypatch):
    import os

    from say_pilot.voice import auto, full_duplex, registry
    from say_pilot.voice.widget import VoicePanel

    panel = VoicePanel.__new__(VoicePanel)
    panel._closed = False
    panel.root = Mock()
    panel.header_var = Mock()
    panel._refresh = Mock()
    panel._rows = {}
    for key in ("alpha", "beta"):
        registry.register(key, f"thread-{key}", "项目")
        auto.write_state({"pid": 81 if key == "alpha" else 82, "status": "listening",
                          "thread_id": f"thread-{key}"}, key)
    registry.write_panel_pid(os.getpid())
    alive = {81, 82}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: pid == os.getpid() or pid in alive)
    monkeypatch.setattr(auto, "_terminate", lambda pid, **kwargs: alive.discard(pid))
    monkeypatch.setattr(full_duplex, "interrupt_listener", Mock())
    monkeypatch.setattr(full_duplex, "interrupt_all_listeners", Mock())
    return panel, alive


def test_close_one_row_then_last_exits_without_global_stop(two_sessions):
    from say_pilot.voice import auto, echo, full_duplex, registry

    panel, alive = two_sessions
    with echo.speaking(owner="alpha"), echo.speaking(owner="beta"):
        panel._close_row("alpha")
        assert alive == {82} and not panel._closed
        assert not echo.is_speaking_for("alpha") and echo.is_speaking_for("beta")
        full_duplex.interrupt_listener.assert_called_once_with("alpha")
        assert [row["session_key"] for row in registry.visible_sessions()] == ["beta"]
        panel._close_row("beta")
        assert not echo.is_speaking() and not alive
        assert panel._closed and registry.panel_pid() is None
        panel.root.destroy.assert_called_once()
        full_duplex.interrupt_all_listeners.assert_not_called()
        assert not auto.stop_marker_ts()


def test_close_panel_stops_listeners_and_speech_once(two_sessions):
    from say_pilot.voice import echo, full_duplex, registry

    panel, alive = two_sessions
    with echo.speaking(owner="alpha"), echo.speaking(owner="beta"):
        panel.close()
        panel.close()
        assert not echo.is_speaking() and not alive
        assert registry.panel_closed() and registry.panel_pid() is None
        assert registry.visible_sessions() == []
        full_duplex.interrupt_all_listeners.assert_called_once()
        panel.root.destroy.assert_called_once()


def test_panel_keeps_row_when_stop_failed(two_sessions, monkeypatch):
    from say_pilot.voice import auto, registry

    panel, _ = two_sessions
    monkeypatch.setattr(auto, "stop", Mock(return_value={"ok": False, "running": True}))
    panel._close_row("alpha")
    assert not registry.is_closed("alpha")
    panel.header_var.set.assert_called()


def test_panel_keeps_delivery_separate_from_recognition():
    from say_pilot.voice._panel import delivery_text, status_text

    state = {"running": True, "transcribing": True, "last_result": {"ok": True}}
    assert status_text(state) == "识别中" and delivery_text(state) == "已发送"
    state.update(transcribing=False, sending=True)
    assert status_text(state) == "监听中" and delivery_text(state) == "发送中"
    state.update(sending=False, last_result={"ok": False})
    assert delivery_text(state) == "发送失败"
    state.update(last_result={"ok": True, "woke": False})
    assert delivery_text(state) == "已排队"
    state.update(stop_reason="voice_command", running=False)
    assert status_text(state) == "已暂停" and delivery_text(state) == "本地指令"


def test_session_row_preserves_first_sentence_while_latest_changes():
    from say_pilot.voice._panel import SessionRow

    row = SessionRow.__new__(SessionRow)
    row.key, row._snapshot, row._width = "alpha", None, 400
    row._title_font = Mock()
    row._title_font.measure.side_effect = len
    for name in ("title", "project", "status", "delivery", "latest", "toggle", "interrupt"):
        setattr(row, name, Mock())
    state = {"first_transcript": "整理文档", "last_transcript": "整理文档", "running": True}
    assert row.update("项目 · alpha", state, False)
    state.update(last_transcript="只保留第二段", sending=True)
    assert row.update("项目 · alpha", state, False)
    assert row.title.configure.call_args.kwargs["text"] == "整理文档"
    assert row.latest.configure.call_args.kwargs["text"] == "只保留第二段"
    assert row.delivery.configure.call_args.kwargs["text"] == "发送中"
    assert not row.update("项目 · alpha", state, False)


def test_panel_cleanup_when_event_loop_exits(two_sessions):
    from say_pilot.voice import registry

    panel, alive = two_sessions
    panel.run()
    assert not alive and registry.panel_pid() is None and panel._closed


def test_panel_interrupt_targets_only_selected_session(monkeypatch):
    from unittest.mock import Mock
    from say_pilot.voice import echo, full_duplex
    from say_pilot.voice.widget import VoicePanel

    panel = VoicePanel.__new__(VoicePanel)
    panel.header_var = Mock()
    send = Mock()
    monkeypatch.setattr(full_duplex, "interrupt_listener", send)
    with echo.speaking(owner="beta"), echo.speaking(owner="alpha"):
        panel._interrupt_speak("alpha")
        assert not echo.is_speaking_for("alpha") and echo.is_speaking_for("beta")
    send.assert_called_once_with("alpha")


def test_panel_still_sends_stop_when_writing_state_fails(monkeypatch):
    from unittest.mock import Mock
    from say_pilot.voice import echo, full_duplex
    from say_pilot.voice.widget import VoicePanel

    panel = VoicePanel.__new__(VoicePanel)
    panel.header_var = Mock()
    send = Mock()
    monkeypatch.setattr(full_duplex, "interrupt_listener", send)
    monkeypatch.setattr(echo, "interrupt", Mock(side_effect=PermissionError()))
    panel._interrupt_speak("alpha")
    send.assert_called_once_with("alpha")
    assert "状态" in panel.header_var.set.call_args.args[0]


def test_interrupt_controls_clear_echo_window_and_resume_listening():
    from say_pilot.voice import echo
    from say_pilot.voice.widget import FloatingVoiceWidget, VoicePanel

    widget = FloatingVoiceWidget.__new__(FloatingVoiceWidget)
    with echo.speaking() as started:
        assert echo.is_speaking() is True
        widget._interrupt_speak()
        assert echo.is_speaking() is False
        assert echo.interrupted_since(started) is True

    class Var:
        def __init__(self):
            self.value = ""

        def set(self, value):
            self.value = value

    panel = VoicePanel.__new__(VoicePanel)
    panel.header_var = Var()
    with echo.speaking():
        panel._interrupt_speak()
        assert echo.is_speaking() is False
    assert "打断" in panel.header_var.value
