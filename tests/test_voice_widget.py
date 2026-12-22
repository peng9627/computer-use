"""悬浮语音按钮的后台循环与暂停语义。"""

from __future__ import annotations

import threading

from computer_use.voice import capture as voice_capture
from computer_use.voice import inbox
from computer_use.voice.pipeline import listen_once
from computer_use.voice.widget import VoiceLoop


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


def test_widget_close_also_stops_auto_listening(monkeypatch):
    from computer_use.voice import auto as voice_auto
    from computer_use.voice.widget import FloatingVoiceWidget

    called = []
    monkeypatch.setattr(
        voice_auto, "stop",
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
