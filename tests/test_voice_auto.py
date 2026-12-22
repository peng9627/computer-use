"""后台连续语音监听：停止语句、线程定位、投递格式、守护循环与状态文件。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from computer_use.voice import auto
from computer_use.voice import capture as voice_capture
from computer_use.voice import session as voice_session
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

    def fake_record(detector, *, sample_rate=16000, device=None, on_pause=None,
                    stop_event=None, should_pause=None):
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


def test_state_and_log_paths_are_scoped_by_session():
    assert auto.state_path("alpha").name == "voice-auto-alpha.json"
    assert auto.log_path("alpha").name == "voice-auto-alpha.log"
    assert auto.state_path("alpha") != auto.state_path("beta")


def test_start_passes_session_key_to_separate_daemons(monkeypatch):
    commands = []

    def fake_popen(command, **kwargs):
        commands.append(command)
        key = command[command.index("--session-key") + 1]
        pid = 100 + len(commands)
        auto.write_state(
            {"pid": pid, "thread_id": f"thread-{key}", "status": "listening"},
            key,
        )
        return _FakeProc(pid)

    monkeypatch.setattr(auto.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(auto, "pid_alive", lambda pid: False)

    alpha = auto.start(thread_id="thread-alpha", session_key="alpha")
    beta = auto.start(thread_id="thread-beta", session_key="beta")

    assert alpha["ok"] is True and alpha["session_key"] == "alpha"
    assert beta["ok"] is True and beta["session_key"] == "beta"
    assert alpha["pid"] != beta["pid"]
    for command, key in zip(commands, ("alpha", "beta")):
        assert command[command.index("--session-key") + 1] == key
    assert auto.read_state("alpha")["thread_id"] == "thread-alpha"
    assert auto.read_state("beta")["thread_id"] == "thread-beta"


def test_stop_only_affects_requested_session(monkeypatch):
    auto.write_state({"pid": 111, "thread_id": "a", "status": "listening"}, "alpha")
    auto.write_state({"pid": 222, "thread_id": "b", "status": "listening"}, "beta")
    alive = {111, 222}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) in alive)
    monkeypatch.setattr(auto, "_terminate", lambda pid: alive.discard(int(pid)))

    out = auto.stop("alpha")

    assert out["stopped"] is True and 111 not in alive
    assert 222 in alive
    assert auto.status("alpha")["running"] is False
    assert auto.status("beta")["running"] is True


def test_stop_all_stops_every_session_and_broadcasts_marker(monkeypatch):
    auto.write_state({"pid": 301, "thread_id": "a", "status": "listening"}, "alpha")
    auto.write_state({"pid": 302, "thread_id": "b", "status": "listening"}, "beta")
    alive = {301, 302}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) in alive)
    monkeypatch.setattr(auto, "_terminate", lambda pid: alive.discard(int(pid)))

    out = auto.stop_all()

    assert out["ok"] is True and out["stopped"] == 2
    assert alive == set()
    assert auto.stop_marker_ts() > 0
    for key in ("alpha", "beta"):
        state = auto.read_state(key)
        assert state["status"] == "stopped"
        assert state["stop_reason"] == "widget_closed"


def test_latest_thread_id_prefers_codex_thread_environment(monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-from-env")
    assert auto.latest_thread_id() == "thread-from-env"


def test_session_key_reuses_codex_thread_id(monkeypatch):
    monkeypatch.delenv("COMPUTER_USE_SESSION_KEY", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-alpha")
    alpha = voice_session.session_key()
    assert alpha == voice_session.session_key()

    monkeypatch.setenv("CODEX_THREAD_ID", "thread-beta")
    assert voice_session.session_key() != alpha


def test_run_auto_keeps_state_in_the_scoped_file_after_delivery(monkeypatch):
    monkeypatch.setattr(auto, "deliver", lambda text, tid: {"ok": True, "queued": True})
    transcripts = iter(["请打开浏览器", "停止监听"])

    def fake_record(detector, *, sample_rate=16000, device=None, on_pause=None,
                    stop_event=None, should_pause=None):
        return b"\x01\x00" * 100, "silence"

    monkeypatch.setattr(voice_capture, "record_utterance", fake_record)
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: next(transcripts),
    )

    state = auto.run_auto("thread-1", handle_signals=False, session_key="alpha")

    assert state["delivered"] == 1
    saved = auto.read_state("alpha")
    assert saved["delivered"] == 1
    assert saved["last_transcript"] == "停止监听"
    assert auto.read_state("hint") == {}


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


def test_status_with_session_key_sees_legacy_daemon(monkeypatch):
    auto.write_state({"pid": 441, "thread_id": "thread-legacy", "status": "listening"})
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) == 441)

    out = auto.status("alpha")

    assert out["running"] is True and out["pid"] == 441


def test_stop_with_session_key_also_stops_legacy_daemon(monkeypatch):
    auto.write_state({"pid": 442, "thread_id": "thread-legacy", "status": "listening"})
    alive = {442}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) in alive)
    monkeypatch.setattr(auto, "_terminate", lambda pid: alive.discard(int(pid)))

    out = auto.stop("alpha")

    assert out["stopped"] is True and alive == set()
    assert auto.read_state()["status"] == "stopped"


def test_start_reuses_legacy_daemon_for_the_same_thread(monkeypatch):
    auto.write_state({"pid": 443, "thread_id": "thread-1", "status": "listening"})
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) == 443)

    out = auto.start(thread_id="thread-1", session_key="alpha")

    assert out["ok"] is True and out["already_running"] is True and out["pid"] == 443
    assert auto.read_state("alpha") == {}


def test_run_auto_does_not_deliver_when_stopped_during_transcription(monkeypatch):
    auto.write_state({})
    delivered = []
    monkeypatch.setattr(
        auto, "deliver",
        lambda text, tid: delivered.append(text) or {"ok": True, "queued": True},
    )

    def fake_record(detector, *, sample_rate=16000, device=None, on_pause=None,
                    stop_event=None, should_pause=None):
        return b"\x01\x00" * 100, "silence"

    def fake_transcribe(self, pcm, sample_rate=16000, language=None):
        auto.request_stop_all()
        return "请打开浏览器"

    monkeypatch.setattr(voice_capture, "record_utterance", fake_record)
    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", fake_transcribe)

    state = auto.run_auto("thread-1", handle_signals=False)

    assert delivered == []
    assert state["status"] == "stopped" and state["stop_reason"] == "widget_closed"
    assert state["delivered"] == 0


def test_run_auto_skips_muted_audio_and_passes_echo_guard(monkeypatch):
    from computer_use.voice import echo

    auto.write_state({})
    delivered = []
    guards = []

    def fake_deliver(text, tid):
        delivered.append(text)
        auto.request_stop_all()
        return {"ok": True, "queued": True}

    def fake_record(detector, *, sample_rate=16000, device=None, on_pause=None,
                    stop_event=None, should_pause=None):
        guards.append(should_pause)
        if len(guards) == 1:
            return b"", "muted"
        return b"\x01\x00" * 100, "silence"

    monkeypatch.setattr(auto, "deliver", fake_deliver)
    monkeypatch.setattr(voice_capture, "record_utterance", fake_record)
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: "请打开浏览器",
    )

    state = auto.run_auto("thread-1", handle_signals=False)

    assert guards[0] is echo.is_speaking
    assert delivered == ["请打开浏览器"]
    assert state["delivered"] == 1
