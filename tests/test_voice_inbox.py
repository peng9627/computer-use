"""悬浮语音窗到当前 agent 会话的 queue 与 voice_next。"""

from __future__ import annotations

import threading
import time

import pytest

from computer_use.mcp_server import ComputerUse
from computer_use.voice import inbox


@pytest.fixture(autouse=True)
def isolate_voice_inbox(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CODEX_SESSION_ID", raising=False)
    monkeypatch.setenv("COMPUTER_USE_CONFIG", str(tmp_path / "computer-use-mcp.conf"))


def test_voice_next_reads_transcript_from_latest_widget_session():
    inbox.append_session_start("old")
    inbox.append_transcript("old", "旧句子")
    inbox.append_session_start("new")
    inbox.append_transcript("new", "请打开浏览器")

    out = ComputerUse().voice_next(wait_seconds=0)

    assert out["ok"] is True
    assert out["transcript"] == "请打开浏览器"
    assert out["needs_model"] is True
    assert out["session"] == "new"


def test_voice_next_consumes_each_transcript_once_and_reports_pause():
    inbox.append_session_start("s")
    inbox.append_transcript("s", "第一句")
    inbox.append_transcript("s", "第二句")
    cu = ComputerUse()

    assert cu.voice_next(wait_seconds=0)["transcript"] == "第一句"
    assert cu.voice_next(wait_seconds=0)["transcript"] == "第二句"
    inbox.append_session_paused("s")

    out = cu.voice_next(wait_seconds=0)
    assert out["ok"] is False
    assert out["error"] == "PAUSED"
    assert out["listening"] is False


def test_voice_next_waits_for_new_transcript():
    inbox.append_session_start("s")
    cu = ComputerUse()

    def speak_later() -> None:
        time.sleep(0.15)
        inbox.append_transcript("s", "现在说话")

    threading.Thread(target=speak_later, daemon=True).start()
    out = cu.voice_next(wait_seconds=2)

    assert out["ok"] is True
    assert out["transcript"] == "现在说话"


def test_voice_next_without_widget_reports_not_listening():
    out = ComputerUse().voice_next(wait_seconds=0)

    assert out["ok"] is False
    assert out["error"] == "NOT_LISTENING"


def test_voice_next_uses_session_scoped_inbox():
    inbox.append_session_start("s", session_key="alpha")
    inbox.append_transcript("s", "来自 alpha", session_key="alpha")
    inbox.append_session_start("s", session_key="beta")
    inbox.append_transcript("s", "来自 beta", session_key="beta")

    alpha = ComputerUse(session_key="alpha")
    beta = ComputerUse(session_key="beta")

    assert alpha.voice_next(wait_seconds=0)["transcript"] == "来自 alpha"
    assert beta.voice_next(wait_seconds=0)["transcript"] == "来自 beta"
