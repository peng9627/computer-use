"""全双工语音链路：端点确认、回声归属、原生 helper 协议与 TTS 路由。"""

from __future__ import annotations

import base64
import json
import math
import os
import random
import socket
import stat
import struct
import sys
import time
from pathlib import Path

import pytest
from voice_samples import voiced_frame

from say_pilot.voice import barge_in, echo, full_duplex, tts
from say_pilot.voice.endpoint import CONTINUOUS_END_SILENCE_MS, EndpointDetector
from say_pilot.voice.full_duplex import (
    BargeInGate,
    FullDuplexError,
    FullDuplexListener,
    normalize_session_key,
    request_speak,
)

RATE = 16000
FRAME_MS = 20


def _sine(ms: int, amp: float, freq: float = 220.0) -> bytes:
    count = RATE * ms // 1000
    return struct.pack(
        f"<{count}h", *[int(amp * math.sin(2 * math.pi * freq * i / RATE)) for i in range(count)]
    )


def speech(ms: int) -> bytes:
    out = bytearray()
    for index in range(ms // FRAME_MS):
        out += voiced_frame(14000 if index % 2 == 0 else 5000)
    return bytes(out)


def silence(ms: int) -> bytes:
    return _sine(ms, 30.0)


def modulated(ms, peak):
    return b"".join(voiced_frame(peak if index % 2 else peak * 0.8)
                    for index in range(ms // 20))


def _chunks(pcm: bytes) -> list[str]:
    size = RATE * FRAME_MS // 1000 * 2
    return [
        base64.b64encode(pcm[i:i + size]).decode("ascii")
        for i in range(0, len(pcm), size)
    ]


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    for name in ("SAY_PILOT_VOICE_FULL_DUPLEX", "SAY_PILOT_AUDIO_HELPER_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "say-pilot.conf"))
    return tmp_path


def test_endpoint_confirm_fires_once_after_continuous_voiced_ms():
    detector = EndpointDetector(confirm_ms=160)
    events = []
    confirmed_at = None
    data = speech(400) + silence(1000)
    for index in range(0, len(data), 640):
        produced = detector.feed(data[index:index + 640])
        events.extend(produced)
        if confirmed_at is None and any(event.kind == "confirm" for event in produced):
            confirmed_at = index // 640
    confirms = [event for event in events if event.kind == "confirm"]
    assert len(confirms) == 1
    assert confirmed_at == 160 // FRAME_MS - 1
    assert any(event.kind == "end" for event in events)
    assert detector.confirmed is False


def test_endpoint_short_noise_and_gaps_do_not_confirm():
    detector = EndpointDetector(confirm_ms=160)
    events = detector.feed(silence(100) + speech(80) + silence(40) + speech(80) + silence(900))
    assert all(event.kind != "confirm" for event in events)
    assert not detector.confirmed


def test_gate_adapts_to_noise_and_tolerates_one_missing_frame():
    gate = BargeInGate()
    gate.feed(_sine(2000, 580))
    gate.arm()
    assert not gate.feed(modulated(80, 3400) + silence(20))
    assert gate.feed(modulated(80, 3400))
    gate.disarm()
    gate.feed(_sine(2000, 7000))
    gate.arm()
    assert gate.threshold_db <= -24


@pytest.mark.parametrize("freq", [50, 100, 220, 900, 1000])
@pytest.mark.parametrize("without_vad", [False, True])
def test_changing_tone_never_cancels_playback_or_work(freq, without_vad):
    listener = FullDuplexListener("tone")
    if without_vad:
        listener._barge_gate._vad = None
    listener._handle_event({"event": "playback_started", "id": "reply"})
    listener._feed_audio(_sine(100, 4500, freq) + _sine(220, 8000, freq) + silence(1200))
    assert listener.playing and not barge_in.active("tone")
    assert listener.next_utterance(0) is None
    listener._feed_audio(speech(200) + silence(1200))
    assert not listener.playing and listener.next_utterance(0)["barge_in"]
    listener.stop()


@pytest.mark.parametrize("noise_fraction", [0.06, 0.12, 0.25])
def test_tone_with_background_noise_cannot_trigger_transcription_or_barge_in(noise_fraction):
    rng = random.Random(17)
    samples = []
    for peak in (4500, 8000) * 6:
        for index in range(1600):
            tone = math.sin(2 * math.pi * 1000 * index / RATE)
            samples.append(int(peak * (tone + noise_fraction * rng.uniform(-1, 1))))
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    gate = BargeInGate()
    gate.arm()
    assert not gate.feed(pcm)
    events = EndpointDetector().feed(pcm + silence(1200))
    assert not any(event.kind in ("pause", "end") for event in events)


def test_gate_requires_speech_and_rejects_steady_tones():
    gate = BargeInGate()
    gate.arm()
    assert not gate.feed(_sine(400, 4800, 300))
    assert not gate.feed(silence(200))
    assert not gate.feed(speech(20) + silence(100))
    assert not gate.feed(speech(80))
    assert gate.feed(speech(80))


def test_barge_gate_ignores_background_and_requires_sustained_voice():
    gate = BargeInGate(confirm_ms=160)
    assert gate.feed(_sine(2000, 400)) is False
    gate.arm()
    assert gate.feed(_sine(400, 400)) is False
    assert gate.feed(_sine(400, 800)) is False
    assert gate.feed(modulated(140, 12000)) is False
    assert gate.feed(voiced_frame(12000)) is True


def test_barge_gate_requires_contiguous_voice_above_ambient_peak():
    gate = BargeInGate(confirm_ms=160)
    gate.feed(_sine(2000, 120))
    gate.arm()
    assert gate.feed(_sine(2000, 120)) is False
    assert gate.feed(modulated(100, 1200)) is False
    assert gate.feed(_sine(40, 30)) is False
    assert gate.feed(modulated(100, 1200)) is False
    assert gate.feed(modulated(160, 1200)) is True


def test_playback_start_ignores_stale_preplayback_confirmation():
    listener = FullDuplexListener(session_key="fresh", confirm_ms=160)
    listener._detector = EndpointDetector(16000, confirm_ms=160)
    listener._detector.feed(speech(300))
    assert listener._detector.confirmed is True
    calls = []
    listener._barge_in = lambda *, from_voice=False: calls.append(from_voice)

    listener._handle_event({"event": "playback_started", "id": "x"})
    assert listener.playing is True
    assert calls == []

    listener._feed_audio(speech(140))
    assert calls == []
    listener._feed_audio(speech(20))
    assert calls == [True]


@pytest.mark.parametrize("during_playback", [False, True])
def test_mid_sentence_pause_keeps_both_halves_together(during_playback):
    listener = FullDuplexListener("pause")
    if during_playback:
        listener._handle_event({"event": "playback_started", "id": "reply"})
    first, second = speech(420), modulated(340, 6000)
    listener._feed_audio(first + silence(920))
    assert listener.next_utterance(0) is None
    listener._feed_audio(second + silence(1200))
    item = listener.next_utterance(0)
    assert item and first + silence(920) + second in item["pcm"]
    assert item["barge_in"] is during_playback
    assert listener.next_utterance(0) is None
    listener.stop()


@pytest.mark.parametrize("before_ms", [100, 320])
def test_playback_start_during_a_word_preserves_the_whole_utterance(before_ms):
    listener = FullDuplexListener("overlap")
    user = speech(before_ms) + modulated(400, 9500)
    boundary = before_ms * 32 + 124
    listener._feed_audio(user[:boundary])
    listener._handle_event({"event": "playback_started", "id": "reply"})
    assert listener.next_utterance(0) is None
    listener._feed_audio(user[boundary:] + silence(1200))
    item = listener.next_utterance(0)
    assert item and item["barge_in"] and user in item["pcm"]
    assert item["generation"] == barge_in.generation("overlap")
    assert listener.next_utterance(0) is None
    listener.stop()


@pytest.mark.parametrize(("before_ms", "after_ms"), [(100, 100), (140, 140), (320, 60), (320, 140)])
def test_word_ending_before_interrupt_confirmation_is_preserved(before_ms, after_ms):
    listener = FullDuplexListener("ending")
    before, after = speech(before_ms), modulated(after_ms, 11000)
    listener._feed_audio(before)
    listener._handle_event({"event": "playback_started", "id": "reply"})
    listener._feed_audio(after + silence(1400))
    item = listener.next_utterance(0)
    assert item and before + after in item["pcm"]
    assert listener.playing and not item["barge_in"] and not barge_in.active("ending")
    assert listener.next_utterance(0) is None
    listener.stop()


def test_playback_start_during_soft_speech_keeps_the_same_threshold():
    listener = FullDuplexListener("soft")
    user = modulated(600, 700)
    boundary = RATE * 320 // 1000 * 2
    listener._feed_audio(user[:boundary])
    listener._handle_event({"event": "playback_started", "id": "reply"})
    listener._feed_audio(user[boundary:] + silence(1200))
    item = listener.next_utterance(0)
    assert item and item["barge_in"] and user in item["pcm"]
    assert listener.next_utterance(0) is None
    listener.stop()


def test_soft_speech_can_continue_past_the_steady_noise_window():
    listener = FullDuplexListener("soft")
    user = modulated(1640, 700)
    listener._feed_audio(user + silence(1200))
    item = listener.next_utterance(0)
    assert item and user in item["pcm"] and item["reason"] == "silence"
    listener.stop()


def test_continuous_speech_can_exceed_fifteen_seconds():
    listener = FullDuplexListener("long")
    user = speech(15600)
    listener._feed_audio(user + silence(1200))
    item = listener.next_utterance(0)
    assert item and item["reason"] == "silence" and item["pcm"].startswith(user)
    assert listener.next_utterance(0) is None
    listener.stop()


def test_finished_phrase_is_delivered_during_playback_without_echo():
    listener = FullDuplexListener("ended")
    user, residual = speech(400), _sine(1600, 460, 300)
    listener._feed_audio(user + silence(300))
    listener._handle_event({"event": "playback_started", "id": "reply"})
    assert listener.next_utterance(0) is None
    listener._feed_audio(residual)
    item = listener.next_utterance(0)
    assert item and user in item["pcm"] and residual[:640] not in item["pcm"]
    assert listener.playing and not item["barge_in"]
    listener.stop()


@pytest.mark.parametrize("without_vad", [False, True])
def test_noise_bursts_do_not_interrupt_or_contaminate_later_speech(without_vad):
    listener = FullDuplexListener("noise")
    if without_vad:
        listener._barge_gate._vad = None
    listener._handle_event({"event": "playback_started", "id": "reply"})
    rng = random.Random(42)
    noise = b"".join(
        struct.pack("<320h", *(rng.randint(-peak, peak) for _ in range(320)))
        for peak in [8000, 3000] * 9
    )
    listener._feed_audio(noise + silence(300) + modulated(100, 12000) + silence(500))
    assert listener.playing and not barge_in.active("noise")
    assert listener.next_utterance(0) is None
    user = speech(340)
    listener._feed_audio(user + silence(1200))
    item = listener.next_utterance(0)
    assert item and item["barge_in"] and user in item["pcm"] and noise[:640] not in item["pcm"]
    listener.stop()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS 全双工套接字")
def test_cleanup_removes_only_refused_socket():
    path = full_duplex.socket_path("stale")
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(str(path))
        server.listen()
        full_duplex.cleanup_stale_socket("stale")
        assert path.exists()
    full_duplex.cleanup_stale_socket("stale")
    assert not path.exists()


def test_echo_owner_kept_during_playback_and_tail():
    with echo.speaking(owner="alpha"):
        assert echo.is_speaking_for("alpha") is True
        assert echo.is_speaking_for("beta") is False
        assert echo.speaking_owner() == "alpha"
    assert echo.is_speaking() is True
    assert echo.speaking_owner() == "alpha"
    assert echo.is_speaking_for("alpha") is True
    assert echo.is_speaking_for("beta") is False


def test_playback_unconfirmed_audio_never_reaches_either_transcription():
    early = []
    listener = FullDuplexListener(session_key="alpha", on_pause=early.append)
    with echo.speaking(owner="alpha"):
        listener._feed_audio(silence(2000))
        listener._handle_event({"event": "playback_started", "id": "reply"})
        listener._feed_audio(_sine(400, 460, 300) + silence(900))
        assert listener.playing
        listener._handle_event({"event": "response", "id": "reply", "ok": True})
    listener._feed_audio(_sine(400, 460, 300) + silence(900))
    assert early == []
    assert listener.next_utterance(timeout=0) is None
    assert not barge_in.active("alpha")


@pytest.mark.parametrize("manual", [False, True])
def test_tail_after_stopping_only_filters_echo_without_cancelling_idle_work(manual):
    listener = FullDuplexListener("tail")
    listener._handle_event({"event": "playback_started", "id": "reply"})
    if manual:
        listener._barge_in()
    listener._handle_event({"event": "response", "id": "reply", "ok": True, "interrupted": manual})
    user = speech(160)
    listener._feed_audio(user + silence(1200))
    item = listener.next_utterance(0)
    assert item and user in item["pcm"] and not item["barge_in"]
    assert barge_in.generation("tail") == 0
    listener.stop()


def test_short_command_straddling_playback_tail_preserves_onset():
    listener = FullDuplexListener(session_key="tail")
    listener._handle_event({"event": "playback_started", "id": "reply"})
    listener._handle_event({"event": "response", "id": "reply", "ok": True})
    user = speech(160)
    listener._feed_audio(user[:640 * 2])
    listener._tail_until = time.monotonic() - 0.001
    listener._feed_audio(user[640 * 2:] + silence(1200))
    item = listener.next_utterance(timeout=0)
    assert item and item["pcm"].startswith(user)
    listener.stop()


def test_direct_playback_cannot_leak_into_a_confirmed_interruption():
    listener = FullDuplexListener("alpha")
    listener._handle_event({"event": "playback_started", "id": "reply"})
    user = speech(300)
    listener._feed_audio(user)
    assert barge_in.active("alpha")
    with echo.speaking(owner="alpha", pending=True):
        assert echo.set_playback("direct")
        residual = modulated(400, 6800)
        listener._feed_audio(residual + silence(1200))
    item = listener.next_utterance(0)
    assert item and item["barge_in"] and user in item["pcm"]
    assert residual[:640] not in item["pcm"]
    listener.stop()


def test_other_playback_clears_stale_work_confirmation(monkeypatch):
    listener = FullDuplexListener(session_key="idle")
    monkeypatch.setattr(barge_in, "busy", lambda key: True)
    listener._feed_audio(speech(60))
    with echo.speaking(owner="other"):
        listener._feed_audio(silence(200))
    echo.interrupt("other")
    monkeypatch.setattr(barge_in, "busy", lambda key: False)
    listener._feed_audio(speech(300) + silence(1200))
    assert not barge_in.active("idle")
    assert not listener.next_utterance(timeout=0)["barge_in"]


def test_speech_interrupts_silent_work_without_cancelling_idle_utterances(monkeypatch):
    listener = FullDuplexListener(session_key="silent")
    listener._feed_audio(speech(300) + silence(1200))
    assert not barge_in.active("silent")
    monkeypatch.setattr(barge_in, "busy", lambda key: key == "silent", raising=False)
    listener._feed_audio(speech(300))
    assert barge_in.active("silent")


@pytest.mark.parametrize(("duration", "settings"), [(80, {"confirm_ms": 80}), (160, {}), (180, {})])
def test_short_confirmed_interruption_reaches_transcription_once(duration, settings):
    listener = FullDuplexListener(session_key="short", **settings)
    listener._handle_event({"event": "playback_started", "id": "reply"})
    listener._feed_audio(speech(duration) + silence(1200))
    assert barge_in.active("short")
    item = listener.next_utterance(timeout=0)
    assert item and item["pcm"].startswith(speech(duration)) and item["barge_in"]
    listener._feed_audio(speech(100) + silence(1200))
    assert listener.next_utterance(timeout=0) is None
    listener.stop()
    assert not barge_in.active("short")


def test_stop_releases_only_the_listeners_own_interrupt():
    first = FullDuplexListener(session_key="short")
    second = FullDuplexListener(session_key="short")
    first._barge_in(from_voice=True)
    second._barge_in(from_voice=True)
    first.stop()
    assert barge_in.active("short")
    second.stop()
    assert not barge_in.active("short")


def test_confirmed_speech_preserves_onset_without_old_playback_audio():
    listener = FullDuplexListener(session_key="alpha")
    listener._handle_event({"event": "playback_started", "id": "reply"})
    listener._feed_audio(_sine(500, 460, 300))
    user = speech(380)
    listener._feed_audio(user[:500])
    listener._feed_audio(user[500:] + silence(1200))
    captured = listener.next_utterance(timeout=0)["pcm"]
    assert user in captured
    assert len(captured) <= len(user) + len(silence(CONTINUOUS_END_SILENCE_MS + 80))


def test_full_duplex_queue_is_bounded_and_stop_never_waits_for_consumers():
    from say_pilot.voice.capture import MicError

    listener = FullDuplexListener("backlog")
    for _ in range(10):
        listener._feed_audio(speech(300) + silence(1100))
    assert listener._utterances.qsize() <= 8
    with pytest.raises(MicError, match="待转写"):
        listener.next_utterance(0)
    listener.stop()


def test_delayed_consumer_keeps_each_early_transcript_with_its_audio():
    from say_pilot.voice.pipeline import VoiceSession

    calls = []
    second = voiced_frame(9000)

    class Recognizer:
        def transcribe(self, pcm, rate, language):
            label = "B" if second in pcm else "A"
            calls.append(label)
            return label

    session = VoiceSession(Recognizer())
    listener = FullDuplexListener(on_pause=session.prepare)
    try:
        first_audio = speech(400) + silence(CONTINUOUS_END_SILENCE_MS)
        listener._feed_audio(first_audio + second * 45 + silence(300))
        first = listener.next_utterance(0)
        assert first["pcm"] == first_audio
        assert session.transcribe(first["pcm"], early=first["early"]) == "A"
        listener._feed_audio(silence(CONTINUOUS_END_SILENCE_MS - 300))
        following = listener.next_utterance(0)
        assert following["pcm"].startswith(second * 45)
        assert session.transcribe(following["pcm"], early=following["early"]) == "B"
        assert calls == ["A", "B"]
    finally:
        session.close()


def test_full_duplex_enabled_respects_platform_and_config(monkeypatch):
    monkeypatch.setattr(full_duplex.sys, "platform", "darwin")
    assert full_duplex.enabled() is True
    (Path(os.environ["SAY_PILOT_CONFIG"])).write_text(
        'SAY_PILOT_VOICE_FULL_DUPLEX = "off"\n', encoding="utf-8"
    )
    assert full_duplex.enabled() is False
    monkeypatch.setenv("SAY_PILOT_VOICE_FULL_DUPLEX", "on")
    assert full_duplex.enabled() is True
    monkeypatch.setattr(full_duplex.sys, "platform", "win32")
    assert full_duplex.enabled() is False


def test_request_speak_returns_none_without_listener(isolated_config):
    path = isolated_config / "voice.wav"
    path.write_bytes(b"RIFF")
    assert request_speak(path, session_key=None, started=time.time()) is None


def test_normalize_session_key_matches_auto_rules():
    assert normalize_session_key(" ab/../c! ") == "abc"
    assert normalize_session_key("x" * 80) == "x" * 32
    assert normalize_session_key(None) is None
    assert normalize_session_key("///") is None


def _write_fake_helper(tmp_path: Path) -> Path:
    script = tmp_path / "fake_helper.py"
    script.write_text(FAKE_HELPER, encoding="utf-8")
    wrapper = tmp_path / "fake-audio-helper"
    wrapper.write_text(
        f"#!/bin/sh\nexec '{sys.executable}' '{script}' \"$@\"\n", encoding="utf-8"
    )
    wrapper.chmod(0o755)
    return wrapper


def _start_listener(monkeypatch, executable: Path, **kwargs) -> FullDuplexListener:
    monkeypatch.setattr(full_duplex.sys, "platform", "darwin")
    monkeypatch.setattr(full_duplex.macos_audio, "ensure_helper", lambda: executable)
    listener = FullDuplexListener(**kwargs)
    listener.start()
    return listener


def test_stalled_input_fails_pending_playback_and_listener(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_HELPER_MODE", "stalled")
    monkeypatch.setattr(full_duplex, "_AUDIO_TIMEOUT_SECONDS", 0.25, raising=False)
    listener = _start_listener(monkeypatch, _write_fake_helper(tmp_path))
    try:
        path = tmp_path / "reply.wav"
        path.write_bytes(b"RIFF")
        result = request_speak(path, session_key=listener.session_key, started=time.time(), timeout=1.5)
        assert result["error"] == "AUDIO_INPUT_STALLED"
        assert not listener.running and "音频" in listener.error
    finally:
        listener.stop()


def test_listener_streams_utterance_and_plays_via_socket(tmp_path, monkeypatch):
    utterance = silence(200) + speech(600) + silence(1200)
    monkeypatch.setenv("FAKE_HELPER_MODE", "utterance")
    monkeypatch.setenv("FAKE_HELPER_CHUNKS", ",".join(_chunks(utterance)))
    executable = _write_fake_helper(tmp_path)
    listener = _start_listener(monkeypatch, executable)
    try:
        assert listener.running is True
        sock = full_duplex.socket_path(listener.session_key)
        assert sock.exists()
        assert stat.S_IMODE(sock.stat().st_mode) == 0o600
        assert full_duplex.listener_available(listener.session_key) is True

        item = listener.next_utterance(timeout=3.0)
        assert item is not None
        assert item["reason"] == "silence"
        assert len(item["pcm"]) >= len(speech(600))

        audio = tmp_path / "reply.wav"
        audio.write_bytes(b"RIFF")
        result = request_speak(
            audio, session_key=listener.session_key, started=time.time(), timeout=3.0
        )
        assert result == {"ok": True, "interrupted": False}
    finally:
        listener.stop()
    assert listener.running is False
    assert not sock.exists()
    assert full_duplex.listener_available(listener.session_key) is False


def test_listener_barge_in_interrupts_playback_and_keeps_user_speech(tmp_path, monkeypatch):
    frames = _chunks(speech(300) + silence(1200))
    schedule = [[0.02, chunk] for chunk in frames]
    monkeypatch.setenv("FAKE_HELPER_MODE", "bargein")
    monkeypatch.setenv("FAKE_HELPER_SPEECH_FRAMES", json.dumps(schedule))
    executable = _write_fake_helper(tmp_path)
    listener = _start_listener(monkeypatch, executable, confirm_ms=160)
    try:
        audio = tmp_path / "reply.wav"
        audio.write_bytes(b"RIFF")
        started = time.time()
        with echo.speaking(owner=listener.session_key) as speak_started:
            result = request_speak(
                audio, session_key=listener.session_key,
                started=speak_started, timeout=5.0,
            )
        assert result is not None
        assert result["ok"] is False and result["interrupted"] is True
        assert echo.is_speaking() is False
        assert echo.interrupted_since(started) is True
        assert barge_in.active(listener.session_key) is True

        item = listener.next_utterance(timeout=4.0)
        assert item is not None
        assert item["reason"] == "silence"
        assert len(item["pcm"]) >= len(speech(300))
        assert listener.playing is False
    finally:
        barge_in.release("default")
        listener.stop()


def test_listener_suppresses_other_session_speech_but_allows_own(tmp_path, monkeypatch):
    executable = _write_fake_helper(tmp_path)
    monkeypatch.setenv("FAKE_HELPER_MODE", "instant")
    listener = _start_listener(monkeypatch, executable, session_key="alpha")
    try:
        audio = speech(500) + silence(1200)
        with echo.speaking(owner="beta"):
            listener._feed_audio(audio)
        assert listener.next_utterance(timeout=0.1) is None

        with echo.speaking(owner="alpha"):
            listener._feed_audio(audio)
        item = listener.next_utterance(timeout=0.5)
        assert item is not None and item["reason"] == "silence"
    finally:
        listener.stop()


def test_listener_start_failure_raises_with_hint_and_cleans_socket(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_HELPER_MODE", "fatal")
    executable = _write_fake_helper(tmp_path)
    monkeypatch.setattr(full_duplex.sys, "platform", "darwin")
    monkeypatch.setattr(full_duplex.macos_audio, "ensure_helper", lambda: executable)
    listener = FullDuplexListener(session_key="broken")
    with pytest.raises(FullDuplexError) as exc_info:
        listener.start()
    assert "没有麦克风权限" in str(exc_info.value)
    assert exc_info.value.hint == "去系统设置允许"
    assert not full_duplex.socket_path("broken").exists()


def test_tts_uses_full_duplex_listener_and_keeps_session_owner(monkeypatch, tmp_path):
    calls = []
    seen = {}

    class Proc:
        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        calls.append(list(cmd))
        output = Path(cmd[cmd.index("-o") + 1])
        output.write_bytes(b"AIFF")
        seen["owner_during"] = echo.speaking_owner()
        assert not echo.is_speaking() and not echo.should_suppress("beta")
        return Proc()

    def fake_request_speak(path, *, session_key, started, timeout=65.0):
        assert echo.is_speaking() and echo.should_suppress("beta")
        assert not echo.should_suppress("alpha")
        seen["path"] = Path(path)
        seen["exists"] = Path(path).is_file()
        seen["session_key"] = session_key
        return {"ok": True, "interrupted": False}

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say" if name == "say" else None)
    monkeypatch.setattr(tts.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: True)
    monkeypatch.setattr(tts.full_duplex, "request_speak", fake_request_speak)

    with tts.session_scope("alpha"):
        assert tts.speak("你好", config=tts.TtsConfig(provider="system", voice="Tingting")) is True

    assert calls and calls[0][0] == "/usr/bin/say"
    assert "-o" in calls[0]
    assert calls[0][-1] == "你好"
    assert seen["exists"] is True
    assert seen["session_key"] == "alpha"
    assert seen["owner_during"] == "alpha"
    assert tts.last_error == ""


def test_tts_full_duplex_interrupt_is_not_an_error(monkeypatch):
    class Proc:
        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"AIFF")
        return Proc()

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    monkeypatch.setattr(tts.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: True)

    def fake_interrupted_speak(path, **kwargs):
        echo.interrupt()
        return {"ok": False, "interrupted": True}

    monkeypatch.setattr(
        tts.full_duplex, "request_speak", fake_interrupted_speak,
    )
    assert tts.speak("很长的一段回答", config=tts.TtsConfig(provider="system")) is False
    assert tts.last_error == ""
    assert echo.is_speaking() is False


def test_tts_without_listener_keeps_old_say_command(monkeypatch):
    calls = []

    class Proc:
        def poll(self):
            return 0

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    monkeypatch.setattr(tts.subprocess, "Popen", lambda cmd, **kw: calls.append(list(cmd)) or Proc())
    monkeypatch.setattr(tts.full_duplex, "listener_available", lambda key: False)
    assert tts.speak("你好", config=tts.TtsConfig(provider="system")) is True
    assert calls == [["/usr/bin/say", "你好"]]


def test_voice_speak_runs_inside_session_scope(monkeypatch, tmp_path):
    from say_pilot.mcp_server import SayPilot

    seen = {}

    def fake_speak(text, *, voice=None):
        seen["session"] = tts.current_session_key()
        return True

    monkeypatch.setattr(tts, "speak", fake_speak)
    out = SayPilot(session_key="alpha").voice_speak("你好")
    assert out["spoken"] is True
    assert seen["session"] == "alpha"
    assert tts.current_session_key() is None


FAKE_HELPER = r'''
import base64, json, os, sys, threading, time

def emit(payload):
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()

mode = os.environ.get("FAKE_HELPER_MODE", "instant")
if mode == "fatal":
    emit({"event": "fatal", "code": "MIC_PERMISSION_DENIED",
          "message": "没有麦克风权限", "hint": "去系统设置允许"})
    sys.exit(2)

emit({"event": "ready", "sample_rate": 16000, "voice_processing": True})
if mode == "utterance":
    for chunk in os.environ.get("FAKE_HELPER_CHUNKS", "").split(","):
        if chunk:
            emit({"event": "audio", "pcm": chunk})
            time.sleep(0.002)

playing = None
lock = threading.Lock()

def emit_speech():
    frames = json.loads(os.environ.get("FAKE_HELPER_SPEECH_FRAMES", "[]"))
    for delay, chunk in frames:
        time.sleep(delay)
        emit({"event": "audio", "pcm": chunk})

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    command = json.loads(line)
    name = command.get("cmd")
    if name == "speak":
        with lock:
            playing = command.get("id")
        emit({"event": "playback_started", "id": command.get("id")})
        if mode in ("instant", "utterance"):
            time.sleep(0.03)
            with lock:
                if playing == command.get("id"):
                    playing = None
                    emit({"event": "response", "id": command.get("id"),
                          "ok": True, "interrupted": False})
        elif mode == "bargein":
            threading.Thread(target=emit_speech, daemon=True).start()
    elif name == "interrupt":
        with lock:
            current = playing
            playing = None
        if current:
            emit({"event": "response", "id": current, "ok": True, "interrupted": True})
        emit({"event": "interrupted"})
    elif name == "status":
        with lock:
            active = playing is not None
        emit({"event": "status", "playing": active, "voice_processing": True})
    elif name == "quit":
        break
'''

