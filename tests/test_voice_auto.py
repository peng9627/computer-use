"""后台连续语音监听：停止语句、线程定位、投递格式、守护循环与状态文件。"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from voice_samples import voiced_frame

from say_pilot.voice import auto, barge_in, full_duplex
from say_pilot.voice import capture as voice_capture
from say_pilot.voice import session as voice_session
from say_pilot.voice import stt as voice_stt


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "say-pilot.conf"))
    return tmp_path


@pytest.mark.parametrize("text", [
    "停止监听", "请停止监听", "停止监听！", "退出语音", "关闭监听",
    "stop listening", "Stop Listening now", "stop voice", "别听了",
    "麻烦你，现在停止监听吧，谢谢。", "请你停止收音", "Please stop voice input now.",
])
def test_stop_phrases_are_recognized(text):
    assert auto.is_stop_phrase(text) is True


@pytest.mark.parametrize("text", [
    "打开浏览器", "停止播放音乐", "scroll down", "",
    "不要停止监听", "你刚才为什么停止监听了", "解释一下停止监听的用法", "停止监听？",
    "“停止监听”", "停止监听之后再打开网页", "don't stop listening", "stop voiceover",
])
def test_normal_speech_is_not_a_stop_phrase(text):
    assert auto.is_stop_phrase(text) is False


def test_format_voice_message_marks_voice_and_asks_for_spoken_reply():
    message = auto.format_voice_message("请打开浏览器")
    assert message.startswith("请打开浏览器")
    assert not message.startswith("[语音]")
    assert "voice_speak" in message


def test_format_voice_message_can_disable_reply_hint(monkeypatch):
    config = auto.config_path()
    config.write_text('SAY_PILOT_VOICE_REPLY_HINT = "off"\n', encoding="utf-8")
    assert auto.format_voice_message("请打开浏览器") == "请打开浏览器"


def test_latest_thread_id_does_not_guess_from_project_files(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    assert auto.latest_thread_id(tmp_path) is None


def test_latest_thread_id_uses_explicit_environment_only(monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-from-env")
    assert auto.latest_thread_id() == "thread-from-env"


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
    assert command[4].startswith("--message=请打开浏览器")
    assert "voice_speak" in command[4]
    assert seen["woke"] == "thread-1"


def test_deliver_reports_failed_wake_without_requeuing(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(auto.sys, "platform", "darwin")
    monkeypatch.setattr(auto, "find_codex_cli", lambda: "/usr/bin/codex")
    run = Mock(side_effect=[Mock(returncode=0), Mock(returncode=1)])
    monkeypatch.setattr(auto.subprocess, "run", run)
    result = auto.deliver("先等一下", "thread-1")
    assert result["ok"] and result["queued"] and not result["woke"]
    assert "唤醒" in result["hint"]
    assert [call.args[0][0] for call in run.call_args_list] == ["/usr/bin/codex", "open"]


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
    assert command[:5] == [auto.sys.executable, "-m", "say_pilot.voice", "auto", "--thread"]
    assert command[5] == "thread-1"
    assert calls["kwargs"].get("start_new_session") is True or auto.sys.platform == "win32"
    assert calls["kwargs"]["stdin"] is auto.subprocess.DEVNULL


def test_panel_can_close_during_listener_startup(monkeypatch):
    monkeypatch.setattr(auto.subprocess, "Popen", lambda *args, **kwargs: _FakeProc(622))
    alive = {622}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(auto, "_terminate", lambda pid, **kwargs: alive.discard(pid))
    result = auto.start("thread-a", session_key="alpha", wait_until_ready=False)
    assert result["running"] and result["status"] == "starting"
    assert auto.read_state("alpha")["pid"] == 622
    assert auto.stop("alpha", thread_id="thread-a")["stopped"]
    assert not alive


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


def test_stale_status_does_not_overwrite_restarted_listener(monkeypatch):
    auto.write_state({"pid": 101, "thread_id": "thread-a", "status": "listening"}, "alpha")

    def check(pid):
        if pid == 101:
            auto.write_state({"pid": 102, "thread_id": "thread-a", "status": "starting"}, "alpha")
        return pid == 102

    monkeypatch.setattr(auto, "pid_alive", check)
    current = auto.status("alpha", thread_id="thread-a")
    assert current["pid"] == 102 and current["running"]
    assert auto.read_state("alpha")["status"] == "starting"


def test_stop_terminates_running_daemon_and_updates_state(monkeypatch):
    auto.write_state({"pid": 555, "thread_id": "thread-1", "status": "listening"})
    alive = {"value": True}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: alive["value"])
    monkeypatch.setattr(auto, "_terminate", lambda pid, **kwargs: alive.update(value=False))
    out = auto.stop()
    assert out["ok"] is True and out["stopped"] is True and out["running"] is False
    assert auto.read_state()["status"] == "stopped"


def _record_phrases(number):
    def record(detector, *, on_utterance, **kwargs):
        for _ in range(number):
            on_utterance(b"\x01\x00" * 100, "silence")
        return b"", "cancelled"

    return record


def test_run_auto_delivers_speech_and_stops_on_voice_command(monkeypatch):
    auto.write_state({})
    monkeypatch.setattr(auto, "deliver", lambda text, tid: {"ok": True, "queued": True})
    transcripts = iter(["请打开浏览器", "停止监听"])

    monkeypatch.setattr(voice_capture, "record_utterance", _record_phrases(2))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: next(transcripts),
    )

    state = auto.run_auto("thread-1", handle_signals=False)

    assert state["status"] == "stopped" and state["stop_reason"] == "voice_command"
    assert state["delivered"] == 1 and state["last_transcript"] == "停止监听"


def test_recording_continues_during_slow_transcription(monkeypatch):
    first_started = threading.Event()
    second_captured = threading.Event()
    closed = threading.Event()
    streams, received, delivered = [], [], []
    quiet = bytes(640)
    first = [voiced_frame(8200), voiced_frame(5200)] * 10
    second = [voiced_frame(6100), voiced_frame(4100)] * 10

    def frames():
        # 等待开口的时间不能占用单句上限，第二句必须在第一句转写完成前录下。
        yield from [quiet] * 95
        yield from first
        yield from [quiet] * 60
        assert first_started.wait(2)
        yield from second
        yield from [quiet] * 60
        second_captured.set()
        while True:
            closed.wait(0.01)
            yield quiet

    class Stream:
        def __init__(self, **kwargs):
            streams.append(self)
            self.frames = frames()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            closed.set()

        def read(self, count):
            return next(self.frames), False

    def transcribe(self, pcm, *args):
        received.append(pcm)
        if len(received) == 1:
            first_started.set()
            assert second_captured.wait(2)
            return "第一句"
        return "停止监听"

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawInputStream=Stream))
    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", transcribe)
    monkeypatch.setattr(auto, "deliver", lambda text, tid: delivered.append(text) or {"ok": True})
    state = auto.run_auto("thread-1", max_seconds=2.0, handle_signals=False)
    assert state["stop_reason"] == "voice_command" and delivered == ["第一句"]
    assert len(streams) == 1 and closed.is_set()
    assert len(received) == 2
    assert b"".join(first) in received[0] and b"".join(second) in received[1]


@pytest.mark.parametrize("during", ["queued", "transcribing"])
def test_completed_input_survives_later_noise_interrupt(monkeypatch, during):
    key = "alpha"
    items = iter([b"first", b"noise", b"stop"])
    delivered = []

    def read(listener, timeout):
        pcm = next(items)
        version = barge_in.generation(key)
        if pcm == b"first" and during == "queued":
            barge_in.arm(key)
        return {"pcm": pcm, "generation": version, "barge_in": pcm == b"noise"}

    def transcribe(self, pcm, *args):
        if pcm == b"first" and during == "transcribing":
            barge_in.arm(key)
        if pcm == b"noise":
            assert barge_in.active(key)
        return {b"first": "保留第一句", b"noise": "[noise]", b"stop": "停止监听"}[pcm]

    monkeypatch.setattr(full_duplex.FullDuplexListener, "start", lambda self: None)
    monkeypatch.setattr(full_duplex.FullDuplexListener, "next_utterance", read)
    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", transcribe)
    monkeypatch.setattr(auto, "deliver", lambda text, tid: delivered.append(text) or {"ok": True})
    auto.run_auto("thread", handle_signals=False, session_key=key, full_duplex=True)
    assert delivered == ["保留第一句"] and not barge_in.active(key)


@pytest.mark.parametrize("mode", ["empty", "stt_error", "delivery_error", "stop", "new_interrupt"])
def test_auto_recovers_after_interrupted_utterance(monkeypatch, mode):
    version = barge_in.arm("alpha")
    items = iter([b"short", b"stop"])

    def read(listener, timeout):
        pcm = next(items)
        if pcm == b"stop":
            assert barge_in.active("alpha") is (mode == "new_interrupt")
        return {"pcm": pcm, "generation": barge_in.generation("alpha"), "barge_in": pcm == b"short"}

    def transcribe(self, pcm, *args):
        if pcm == b"stop" or mode == "stop":
            return "停止监听"
        if mode == "stt_error":
            raise voice_stt.SttError("未识别")
        if mode == "empty":
            return ""
        return "停"

    def deliver(text, tid):
        if mode == "new_interrupt":
            assert barge_in.arm("alpha") > version
            return {"ok": True}
        return {"ok": False, "error": "DELIVERY_FAILED"}

    monkeypatch.setattr(full_duplex.FullDuplexListener, "start", lambda self: None)
    monkeypatch.setattr(full_duplex.FullDuplexListener, "next_utterance", read)
    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", transcribe)
    monkeypatch.setattr(auto, "deliver", deliver)
    state = auto.run_auto("thread", handle_signals=False, session_key="alpha", full_duplex=True)
    assert not state.get("last_error")
    assert barge_in.active("alpha") is (mode == "new_interrupt")


@pytest.mark.parametrize(("status", "alive"), [("stopped", True), ("listening", False), ("error", True)])
def test_public_state_never_advertises_inactive_duplex(status, alive):
    result = auto._public_state({"status": status, "full_duplex": True}, alive)
    assert result["full_duplex"] is False


def test_auto_stalled_input_switches_to_legacy_capture(monkeypatch):
    def stalled(listener, timeout):
        listener.error = "输入音频中断"
        return None

    monkeypatch.setattr(full_duplex.FullDuplexListener, "start", lambda self: None)
    monkeypatch.setattr(full_duplex.FullDuplexListener, "next_utterance", stalled)
    monkeypatch.setattr(voice_capture, "record_utterance", _record_phrases(1))
    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", lambda *args: "停止监听")
    state = auto.run_auto("thread", handle_signals=False, full_duplex=True)
    assert not state["full_duplex"] and state["stop_reason"] == "voice_command"
    assert state["full_duplex_error"] == "输入音频中断"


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
    monkeypatch.setattr(auto, "_terminate", lambda pid, **kwargs: alive.discard(int(pid)))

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
    monkeypatch.setattr(auto, "_terminate", lambda pid, **kwargs: alive.discard(int(pid)))

    out = auto.stop_all()

    assert out["ok"] is True and out["stopped"] == 2
    assert alive == set()
    assert auto.stop_marker_ts() > 0
    for key in ("alpha", "beta"):
        state = auto.read_state(key)
        assert state["status"] == "stopped"
        assert state["stop_reason"] == "widget_closed"


def test_stopping_ignores_reused_pids_and_preserves_failed_state(monkeypatch):
    calls = []
    auto.write_state({"pid": 101, "status": "stopped"}, "old")
    auto.write_state({"pid": 102, "status": "listening"}, "active")
    monkeypatch.setattr(auto, "pid_alive", lambda pid: True)
    monkeypatch.setattr(auto, "_terminate", lambda pid, **kwargs: calls.append(pid) or False)
    assert auto.stop("old")["ok"]
    result = auto.stop_all()
    assert calls == [102]
    assert not result["ok"] and not result["stopped"]
    assert auto.read_state("active")["status"] == "listening"


def test_terminate_checks_listener_identity(monkeypatch):
    from say_pilot.voice._process import is_listener

    command = "python -m say_pilot.voice auto --thread thread-a --parent-pid 100 --session-key alpha"
    result = SimpleNamespace(returncode=0, stdout=command)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)
    assert is_listener(421, "thread-a", "alpha")
    assert not is_listener(421, "thread-b", "alpha")
    assert not is_listener(421, "thread-a", "beta")
    result.stdout = "python -c print " + command
    assert not is_listener(421, "thread-a", "alpha")
    result.stdout = "python -m say_pilot.voice widget --managed --panel"
    assert not is_listener(421, "thread-a", "alpha")


def test_each_listener_is_reaped_after_external_stop(monkeypatch, tmp_path):
    processes = []
    popen = subprocess.Popen

    def spawn(command, **kwargs):
        key = command[command.index("--session-key") + 1]
        proc = popen([
            sys.executable, "-B", "-c",
            "import sys, time, pathlib\n"
            "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.01)",
            str(tmp_path / key),
        ], **kwargs)
        processes.append(proc)
        auto.write_state({"pid": proc.pid, "thread_id": key, "status": "listening"}, key)
        return proc

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(subprocess, "Popen", spawn)
            for key in ("alpha", "beta"):
                assert auto.start(thread_id=key, session_key=key)["running"]
        for index, key in enumerate(("alpha", "beta")):
            (tmp_path / key).touch()
            deadline = time.monotonic() + 2
            while processes[index].returncode is None and time.monotonic() < deadline:
                time.sleep(0.02)
            assert processes[index].returncode == 0
            if index == 0:
                assert processes[1].returncode is None
    finally:
        for key in ("alpha", "beta"):
            (tmp_path / key).touch(exist_ok=True)
        for proc in processes:
            proc.wait(timeout=3)


def test_latest_is_visible_before_delivery_and_title_survives_resume(monkeypatch):
    auto.write_state({"status": "stopped", "thread_id": "thread-a", "first_transcript": "整理文档"}, "alpha")
    phrases = iter(["打开左边的文件", "[noise]", "第二行", "停止监听"])
    seen = []

    def deliver(text, thread_id):
        state = auto.status("alpha", thread_id=thread_id)
        seen.append((state["first_transcript"], state["last_transcript"], state.get("sending")))
        return {"ok": True, "queued": True}

    monkeypatch.setattr(auto, "deliver", deliver)
    monkeypatch.setattr(voice_capture, "record_utterance", _record_phrases(4))
    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", lambda *args: next(phrases))
    state = auto.run_auto("thread-a", session_key="alpha", handle_signals=False)
    assert seen == [("整理文档", "打开左边的文件", True), ("整理文档", "第二行", True)]
    assert state["last_transcript"] == "停止监听" and not state.get("sending")
    assert state["delivered"] == 2


def test_session_key_reuses_codex_thread_id(monkeypatch):
    monkeypatch.delenv("SAY_PILOT_SESSION_KEY", raising=False)
    monkeypatch.setenv("CODEX_THREAD_ID", "thread-alpha")
    alpha = voice_session.session_key()
    assert alpha == voice_session.session_key()

    monkeypatch.setenv("CODEX_THREAD_ID", "thread-beta")
    assert voice_session.session_key() != alpha


def test_run_auto_keeps_state_in_the_scoped_file_after_delivery(monkeypatch):
    monkeypatch.setattr(auto, "deliver", lambda text, tid: {"ok": True, "queued": True})
    transcripts = iter(["请打开浏览器", "停止监听"])

    monkeypatch.setattr(voice_capture, "record_utterance", _record_phrases(2))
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

    from say_pilot.mcp_server import build_server

    tools = {t.name: t for t in asyncio.run(build_server().list_tools())}
    for name in ("voice_auto_start", "voice_auto_stop", "voice_auto_status"):
        assert name in tools, name
        annotations = tools[name].annotations
        assert annotations is not None and annotations.destructive_hint is not True
    assert tools["voice_auto_status"].annotations.read_only_hint is True
    assert tools["voice_auto_start"].annotations.read_only_hint is False


def test_status_with_session_key_does_not_see_unrelated_legacy_daemon(monkeypatch):
    auto.write_state({"pid": 441, "thread_id": "thread-legacy", "status": "listening"})
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) == 441)

    out = auto.status("alpha")

    assert out["running"] is False and out["status"] == "stopped"


def test_stop_with_session_key_does_not_stop_unrelated_legacy_daemon(monkeypatch):
    auto.write_state({"pid": 442, "thread_id": "thread-legacy", "status": "listening"})
    alive = {442}
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) in alive)
    monkeypatch.setattr(auto, "_terminate", lambda pid, **kwargs: alive.discard(int(pid)))

    out = auto.stop("alpha")

    assert out["stopped"] is False and alive == {442}
    assert auto.read_state()["status"] == "listening"


def test_start_reuses_legacy_daemon_for_the_same_thread(monkeypatch):
    auto.write_state({"pid": 443, "thread_id": "thread-1", "status": "listening"})
    monkeypatch.setattr(auto, "pid_alive", lambda pid: int(pid) == 443)

    out = auto.start(thread_id="thread-1", session_key="alpha")

    assert out["ok"] is True and out["already_running"] is True and out["pid"] == 443
    assert auto.read_state("alpha")["migrated_from"] == "voice-auto.json"


def test_run_auto_does_not_deliver_when_stopped_during_transcription(monkeypatch):
    auto.write_state({})
    delivered = []
    monkeypatch.setattr(
        auto, "deliver",
        lambda text, tid: delivered.append(text) or {"ok": True, "queued": True},
    )

    def fake_transcribe(self, pcm, sample_rate=16000, language=None):
        auto.request_stop_all()
        return "请打开浏览器"

    monkeypatch.setattr(voice_capture, "record_utterance", _record_phrases(1))
    monkeypatch.setattr(voice_stt.TranscriptionClient, "transcribe", fake_transcribe)

    state = auto.run_auto("thread-1", handle_signals=False)

    assert delivered == []
    assert state["status"] == "stopped" and state["stop_reason"] == "widget_closed"
    assert state["delivered"] == 0


def test_run_auto_skips_muted_audio_and_passes_echo_guard(monkeypatch):
    from say_pilot.voice import echo

    auto.write_state({})
    delivered = []
    guards = []

    def fake_deliver(text, tid):
        delivered.append(text)
        auto.request_stop_all()
        return {"ok": True, "queued": True}

    def fake_record(detector, *, should_pause, on_utterance, **kwargs):
        guards.append(should_pause)
        if len(guards) == 1:
            return b"", "muted"
        on_utterance(b"\x01\x00" * 100, "silence")
        return b"", "cancelled"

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


def test_run_auto_disables_speculative_early_transcription(monkeypatch):
    from say_pilot.voice import pipeline

    auto.write_state({})
    seen = {}
    original = pipeline.VoiceSession

    class SpySession(original):
        def __init__(self, *args, **kwargs):
            seen.update(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(pipeline, "VoiceSession", SpySession)
    monkeypatch.setattr(voice_capture, "record_utterance", _record_phrases(1))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: "停止监听",
    )

    state = auto.run_auto("thread-1", handle_signals=False)

    assert seen.get("early") is False
    assert state["stop_reason"] == "voice_command"


def test_run_auto_ignores_noise_transcripts_and_delivers_clean_command(monkeypatch):
    auto.write_state({})
    delivered = []
    transcripts = iter([
        "<|speaker:0|> [noise]",
        "<|speaker:0|> [咳嗽声]咳咳。[清嗓子]嗯。[咔嚓声]",
        "<|speaker:0|> [咳嗽声] 打开浏览器",
    ])

    def fake_deliver(text, tid):
        delivered.append(text)
        auto.request_stop_all()
        return {"ok": True, "queued": True}

    monkeypatch.setattr(auto, "deliver", fake_deliver)
    monkeypatch.setattr(voice_capture, "record_utterance", _record_phrases(3))
    monkeypatch.setattr(
        voice_stt.TranscriptionClient, "transcribe",
        lambda self, pcm, sample_rate=16000, language=None: next(transcripts),
    )

    state = auto.run_auto("thread-1", handle_signals=False)

    assert delivered == ["打开浏览器"]
    assert state["delivered"] == 1
    assert state["last_transcript"] == "打开浏览器"
    assert state["first_transcript"] == "打开浏览器"
