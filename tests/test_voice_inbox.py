"""悬浮语音窗到当前 agent 会话的 queue 与 voice_next。"""

from __future__ import annotations

import threading
import time

import pytest

from say_pilot.mcp_server import SayPilot
from say_pilot.voice import barge_in, inbox


@pytest.fixture(autouse=True)
def isolate_voice_inbox(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "say-pilot.conf"))


def test_voice_next_reads_transcript_from_latest_widget_session():
    inbox.append_session_start("old")
    inbox.append_transcript("old", "旧句子")
    inbox.append_session_start("new")
    inbox.append_transcript("new", "请打开浏览器")

    out = SayPilot().voice_next(wait_seconds=0)

    assert out["ok"] is True
    assert out["transcript"] == "请打开浏览器"
    assert out["needs_model"] is True
    assert out["session"] == "new"


def test_voice_next_consumes_each_transcript_once_and_reports_pause():
    inbox.append_session_start("s")
    inbox.append_transcript("s", "第一句")
    inbox.append_transcript("s", "第二句")
    cu = SayPilot()

    assert cu.voice_next(wait_seconds=0)["transcript"] == "第一句"
    assert cu.voice_next(wait_seconds=0)["transcript"] == "第二句"
    inbox.append_session_paused("s")

    out = cu.voice_next(wait_seconds=0)
    assert out["ok"] is False
    assert out["error"] == "PAUSED"
    assert out["listening"] is False


def test_voice_next_waits_for_new_transcript():
    inbox.append_session_start("s")
    cu = SayPilot()

    def speak_later() -> None:
        time.sleep(0.15)
        inbox.append_transcript("s", "现在说话")

    threading.Thread(target=speak_later, daemon=True).start()
    out = cu.voice_next(wait_seconds=2)

    assert out["ok"] is True
    assert out["transcript"] == "现在说话"


def test_voice_next_releases_barge_in_after_delivering_transcript():
    inbox.append_session_start("s", session_key="alpha")
    inbox.append_transcript("s", "旧指令", session_key="alpha")
    barge_in.arm("alpha")
    cu = SayPilot(session_key="alpha")
    assert cu.voice_next(wait_seconds=0)["error"] == "NO_SPEECH"
    assert barge_in.active("alpha")

    inbox.append_transcript("s", "改点左边", session_key="alpha")
    out = cu.voice_next(wait_seconds=0)

    assert out["transcript"] == "改点左边"
    assert barge_in.active("alpha") is False


def test_inbox_cursor_is_not_reset_when_switching_threads(monkeypatch):
    cu = SayPilot()
    for name in ("first", "second"):
        monkeypatch.setenv("CODEX_THREAD_ID", name)
        inbox.append_session_start(name, session_key=cu.session_key)
        inbox.append_transcript(name, name, session_key=cu.session_key)
        assert cu.voice_next(wait_seconds=0)["transcript"] == name
    monkeypatch.setenv("CODEX_THREAD_ID", "first")
    assert cu.voice_next(wait_seconds=0)["error"] == "NO_SPEECH"


def test_voice_next_without_widget_reports_not_listening():
    out = SayPilot().voice_next(wait_seconds=0)

    assert out["ok"] is False
    assert out["error"] == "NOT_LISTENING"


def test_voice_next_uses_session_scoped_inbox():
    inbox.append_session_start("s", session_key="alpha")
    inbox.append_transcript("s", "来自 alpha", session_key="alpha")
    inbox.append_session_start("s", session_key="beta")
    inbox.append_transcript("s", "来自 beta", session_key="beta")

    alpha = SayPilot(session_key="alpha")
    beta = SayPilot(session_key="beta")

    assert alpha.voice_next(wait_seconds=0)["transcript"] == "来自 alpha"
    assert beta.voice_next(wait_seconds=0)["transcript"] == "来自 beta"
