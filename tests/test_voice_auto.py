"""后台连续语音监听：停止语句、线程定位、投递格式、守护循环与状态文件。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from computer_use.voice import auto
from computer_use.voice import capture as voice_capture
from computer_use.voice import stt as voice_stt


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPUTER_USE_CONFIG", str(tmp_path / "computer-use-mcp.conf"))
    return tmp_path


@pytest.mark.parametrize("text", [
    "停止监听", "请停止监听", "停止监听！", "退出语音", "关闭监听",
    "stop listening", "Stop Listening now", "stop voice", "别听了",
])
def test_stop_phrases_are_recognized(text):
    assert auto.is_stop_phrase(text) is True


@pytest.mark.parametrize("text", ["打开浏览器", "停止播放音乐", "scroll down", ""])
def test_normal_speech_is_not_a_stop_phrase(text):
    assert auto.is_stop_phrase(text) is False


def test_format_voice_message_marks_voice_and_asks_for_spoken_reply():
    message = auto.format_voice_message("请打开浏览器")
    assert message.startswith("[语音] 请打开浏览器")
    assert "voice_speak" in message


def test_latest_thread_id_prefers_matching_cwd_and_recent_update(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    db = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("create table threads (id text, cwd text, archived integer, updated_at integer)")
    conn.executemany(
        "insert into threads values (?, ?, ?, ?)",
        [
            ("thread-other", "/tmp/other-project", 0, 300),
            ("thread-old", str(tmp_path), 0, 100),
            ("thread-new", str(tmp_path), 0, 200),
            ("thread-archived", str(tmp_path), 1, 999),
        ],
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    assert auto.latest_thread_id(tmp_path) == "thread-new"
    assert auto.latest_thread_id("/tmp/other-project") == "thread-other"


def test_latest_thread_id_falls_back_to_newest_session_file(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    day = codex_home / "sessions" / "2026" / "12" / "22"
    day.mkdir(parents=True)
    old = day / "rollout-2026-12-22T10-00-00-11111111-1111-1111-1111-111111111111.jsonl"
    new = day / "rollout-2026-12-22T11-00-00-22222222-2222-2222-2222-222222222222.jsonl"
    old.write_text("{}", encoding="utf-8")
    new.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    assert auto.latest_thread_id(tmp_path) == "22222222-2222-2222-2222-222222222222"


def test_deliver_queues_message_and_wakes_thread(monkeypatch):
    seen = {}
    monkeypatch.setattr(auto, "find_codex_cli", lambda: "/usr/bin/codex")
    monkeypatch.setattr(auto, "wake_thread", lambda tid: seen.setdefault("woke", tid) and True)

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        return Done()

    monkeypatch.setattr(auto.subprocess, "run", fake_run)
    out = auto.deliver("请打开浏览器", "thread-1")

    assert out["ok"] is True and out["queued"] is True
    command = seen["command"]
    assert command[:4] == ["/usr/bin/codex", "queue", "--thread", "thread-1"]
    assert command[4].startswith("--message=[语音] 请打开浏览器")
    assert seen["woke"] == "thread-1"


def test_deliver_reports_missing_cli(monkeypatch):
    monkeypatch.setattr(auto, "find_codex_cli", lambda: None)
    out = auto.deliver("你好", "thread-1")
    assert out["ok"] is False and out["error"] == "CODEX_CLI_NOT_FOUND"


class _FakeProc:
    def __init__(self, pid: int, on_spawn=None) -> None:
        self.pid = pid
        self.returncode = None
        if on_spawn is not None:
            on_spawn(pid)

    def poll(self):
        return self.returncode


def test_start_spawns_detached_daemon_and_reports_listening(monkeypatch):
    calls = {}

    def fake_popen(command, **kwargs):
        calls["command"] = command
        calls["kwargs"] = kwargs

        def write_state(pid):
            auto.write_state({"pid": pid, "thread_id": "thread-1", "status": "listening", "delivered": 0})

        return _FakeProc(4321, write_state)

    monkeypatch.setattr(auto.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(auto, "pid_alive", lambda pid: False)
    out = auto.start(thread_id="thread-1")

    assert out["ok"] is True and out["running"] is True and out["pid"] == 4321
    command = calls["command"]
    assert command[:5] == [auto.sys.executable, "-m", "computer_use.voice", "auto", "--thread"]
    assert command[5] == "thread-1"
    assert calls["kwargs"].get("start_new_session") is True or auto.sys.platform == "win32"
    assert calls["kwargs"]["stdin"] is auto.subprocess.DEVNULL


def test_start_returns_already_running_for_same_thread(monkeypatch):
    auto.write_state({"pid": 777, "thread_id": "thread-1", "status": "listening", "delivered": 2})
    monkeypatch.setattr(auto, "pid_alive", lambda pid: True)
    out = auto.start(thread_id="thread-1")
    assert out["ok"] is True and out["already_running"] is True and out["delivered"] == 2


def test_status_marks_stale_listening_state_as_stopped(monkeypatch):
    auto.write_state({"pid": 999, "thread_id": "thread-1", "status": "listening", "delivered": 1})
    monkeypatch.setattr(auto, "pid_alive", lambda pid: False)
    out = auto.status()
    assert out["running"] is False and out["status"] == "stopped"
    assert auto.read_state()["status"] == "stopped"


def test_stop_terminates_running_daemon_and_updates_state(monkeypatch):
    auto.write_state({"pid": 555, "thread_id": "thread-1", "status": "listening"})
    alive = {"value": True}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: alive["value"])
    monkeypatch.setattr(auto, "_terminate", lambda pid: alive.update(value=False))
    out = auto.stop()
    assert out["ok"] is True and out["stopped"] is True and out["running"] is False
    assert auto.read_state()["status"] == "stopped"


def test_run_auto_delivers_speech_and_stops_on_voice_command(monkeypatch):
    auto.write_state({})
    monkeypatch.setattr(auto, "deliver", lambda text, tid: {"ok": True, "queued": True})
    transcripts = iter(["请打开浏览器", "停止监听"])

    def fake_record(detector, *, sample_rate=16000, device=None, on_pause=None, stop_event=None):
        return b"\x01\x00" * 100, "silence"

    monkeypatch.setattr(voice_capture, "record_utterance", fake_record)
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: next(transcripts),
    )

    state = auto.run_auto("thread-1", handle_signals=False)

    assert state["status"] == "stopped" and state["stop_reason"] == "voice_command"
    assert state["delivered"] == 1 and state["last_transcript"] == "停止监听"


def test_run_auto_reports_microphone_error(monkeypatch):
    monkeypatch.setattr(
        voice_capture, "record_utterance",
        lambda *a, **kw: (_ for _ in ()).throw(voice_capture.MicError("没有麦克风", "检查权限")),
    )
    state = auto.run_auto("thread-1", handle_signals=False)
    assert state["status"] == "error" and state["error"] == "MIC_ERROR"
    assert state["hint"] == "检查权限"


def test_state_file_is_json_under_config_directory():
    assert auto.state_path().name == "voice-auto.json"
    assert auto.state_path().parent == auto.config_path().parent
    auto.write_state({"status": "listening"})
    assert json.loads(auto.state_path().read_text(encoding="utf-8"))["status"] == "listening"


def test_auto_tools_are_registered_and_not_destructive():
    pytest.importorskip("mcp.server.mcpserver")
    import asyncio

    from computer_use.mcp_server import build_server

    tools = {t.name: t for t in asyncio.run(build_server().list_tools())}
    for name in ("voice_auto_start", "voice_auto_stop", "voice_auto_status"):
        assert name in tools, name
        annotations = tools[name].annotations
        assert annotations is not None and annotations.destructive_hint is not True
    assert tools["voice_auto_status"].annotations.read_only_hint is True
    assert tools["voice_auto_start"].annotations.read_only_hint is False
