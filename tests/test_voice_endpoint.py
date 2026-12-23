"""端点检测：用合成 PCM 验证状态机，不需要麦克风。"""

from __future__ import annotations

import math
import struct
import sys
import threading
import types

from say_pilot.voice import capture
from say_pilot.voice.endpoint import EndpointDetector

RATE = 16000
FRAME = RATE * 20 // 1000


def _sine(ms: int, amp: float, freq: float = 220.0) -> bytes:
    n = RATE * ms // 1000
    return struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * freq * i / RATE)) for i in range(n)])


def speech(ms: int) -> bytes:
    """音量逐帧起伏的「人声」：避免被稳态噪声逃逸误判。"""
    out = bytearray()
    frames = ms // 20
    for i in range(frames):
        amp = 14000 if i % 2 == 0 else 5000
        out += _sine(20, amp)
    return bytes(out)


def silence(ms: int, amp: float = 30.0) -> bytes:
    return _sine(ms, amp)


def feed_all(det: EndpointDetector, data: bytes, chunk: int = 320) -> list:
    events = []
    for i in range(0, len(data), chunk):
        events.extend(det.feed(data[i:i + chunk]))
    return events


def test_normal_utterance_emits_pause_and_silence_end():
    det = EndpointDetector()
    audio = silence(400) + speech(600) + silence(1000)
    events = feed_all(det, audio, chunk=160)  # 5ms 的零碎块，考验拼接
    kinds = [e.kind for e in events]
    assert kinds[0] == "speech_start"
    assert "pause" in kinds
    end = events[-1]
    assert end.kind == "end" and end.reason == "silence"
    assert end.pcm and len(end.pcm) > len(speech(600)) - 320
    assert not det.active


def test_pause_event_carries_partial_audio():
    det = EndpointDetector()
    events = feed_all(det, silence(200) + speech(500) + silence(400))
    pause = next(e for e in events if e.kind == "pause")
    assert pause.pcm and len(pause.pcm) >= FRAME * 20
    assert det.active and det.utterance_pcm()


def test_recording_reuses_pause_only_when_no_speech_follows():
    from unittest.mock import Mock
    from say_pilot.voice.pipeline import VoiceSession

    recognizer = Mock()
    recognizer.transcribe.return_value = "已识别"
    session = VoiceSession(recognizer)
    try:
        recording = session.new_detector()
        events = recording.feed(speech(400) + silence(300))
        pause = events[-1]
        session.on_pause(pause.pcm)
        end = recording.feed(silence(500))[-1]
        assert end.reuse_pause and end.pcm != pause.pcm
        assert session.transcribe(end.pcm) == "已识别"
        recognizer.transcribe.assert_called_once_with(pause.pcm, RATE, None)

        recording = session.new_detector()
        session.on_pause(recording.feed(speech(400) + silence(300))[-1].pcm)
        recording.feed(speech(120))
        end = recording.flush()[0]
        assert not end.reuse_pause
        session.transcribe(end.pcm)
        assert any(call.args[0] == end.pcm for call in recognizer.transcribe.call_args_list)
    finally:
        session.close()


def test_short_click_is_discarded():
    det = EndpointDetector()
    events = feed_all(det, silence(200) + _sine(80, 12000) + silence(1200))
    assert all(e.kind != "end" for e in events)
    assert not det.active


def test_max_duration_always_ends():
    det = EndpointDetector(max_ms=900)
    events = feed_all(det, speech(3000))
    end = next(e for e in events if e.kind == "end")
    assert end.reason == "max_duration"
    assert end.pcm


def test_steady_background_noise_escapes():
    det = EndpointDetector()
    audio = silence(200) + speech(400) + _sine(2500, 8000)
    events = feed_all(det, audio)
    ends = [e for e in events if e.kind == "end"]
    assert ends and ends[0].reason == "noise"


def test_quiet_room_noise_never_starts_speech():
    det = EndpointDetector()
    events = feed_all(det, _sine(1500, 90))
    assert events == [] and not det.active
    events = feed_all(det, speech(400) + silence(1000))
    assert any(e.kind == "speech_start" for e in events)


def test_flush_ends_active_utterance_only():
    assert EndpointDetector().flush() == []
    det = EndpointDetector()
    feed_all(det, speech(500))
    assert det.active
    out = det.flush()
    assert len(out) == 1 and out[0].kind == "end" and out[0].reason == "flush"
    assert not det.active


def test_record_utterance_stops_when_room_stays_silent(monkeypatch):
    created = []

    class FakeStream:
        def __init__(self, **_kwargs):
            self.closed = False
            self.reads = 0
            created.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.closed = True
            return False

        def read(self, frames):
            self.reads += 1
            return b"\x00\x00" * frames, False

    fake_sounddevice = types.SimpleNamespace(RawInputStream=FakeStream)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sounddevice)

    pcm, reason = capture.record_utterance(EndpointDetector(max_ms=60))

    assert pcm == b"" and reason == "no_speech"
    assert created[0].closed is True
    assert created[0].reads == 3


def test_record_utterance_stop_event_cancels_immediately(monkeypatch):
    created = []
    stop_event = threading.Event()

    class FakeStream:
        def __init__(self, **_kwargs):
            self.closed = False
            self.reads = 0
            created.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.closed = True
            return False

        def read(self, frames):
            self.reads += 1
            stop_event.set()
            return b"\x00\x00" * frames, False

    fake_sounddevice = types.SimpleNamespace(RawInputStream=FakeStream)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sounddevice)

    pcm, reason = capture.record_utterance(EndpointDetector(max_ms=60), stop_event=stop_event)

    assert pcm == b"" and reason == "cancelled"
    assert created[0].closed is True
    assert created[0].reads == 1
