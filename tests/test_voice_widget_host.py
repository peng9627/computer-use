"""MCP 会话按需管理悬浮语音窗的生命周期。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

from say_pilot.voice import registry
from say_pilot.voice.widget_host import VoiceWidgetHost, widget_activity_middleware


class FakeStdin:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeProc:
    def __init__(self, code: int | None = None, pid: int = 1234) -> None:
        self.pid = pid
        self.returncode = code
        self.stdin = FakeStdin()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


def test_host_starts_widget_once_and_stops_it_with_stdin():
    calls = []
    proc = FakeProc()

    def fake_popen(command, **kwargs):
        calls.append((command, kwargs))
        return proc

    host = VoiceWidgetHost(env={"PATH": "/usr/bin"}, popen=fake_popen)
    first = host.ensure_started()
    second = host.ensure_started()

    assert first["running"] is True and second["pid"] == 1234
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command == [sys.executable, "-m", "say_pilot.voice", "widget", "--managed"]
    assert kwargs["stdin"] == subprocess.PIPE
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert any(part.endswith("src") for part in kwargs["env"]["PYTHONPATH"].split(os.pathsep))
    assert host.status()["running"] is True
    assert host.stop()["stopped"] is True
    assert proc.stdin.closed is True


def test_host_backs_off_after_immediate_exit():
    calls = []
    proc = FakeProc(code=2)

    def fake_popen(command, **kwargs):
        calls.append(command)
        return proc

    host = VoiceWidgetHost(popen=fake_popen)
    first = host.ensure_started()
    second = host.ensure_started()

    assert first["running"] is True
    assert second["running"] is False
    assert "Tk" in second["error"]
    assert len(calls) == 1


def test_middleware_starts_widget_only_for_tool_calls():
    class Host:
        def __init__(self) -> None:
            self.calls = 0

        def ensure_started(self) -> None:
            self.calls += 1

    host = Host()
    middleware = widget_activity_middleware(host)

    async def call_next(ctx):
        return ctx.method

    class Ctx:
        def __init__(self, method: str) -> None:
            self.method = method

    assert asyncio.run(middleware(Ctx("initialize"), call_next)) == "initialize"
    assert host.calls == 0
    assert asyncio.run(middleware(Ctx("tools/call"), call_next)) == "tools/call"
    assert host.calls == 1


def test_host_does_not_restart_after_widget_closed_by_user():
    calls = []
    procs = [FakeProc(), FakeProc(pid=5678)]

    def fake_popen(command, **kwargs):
        calls.append(command)
        return procs[len(calls) - 1]

    host = VoiceWidgetHost(popen=fake_popen)
    assert host.ensure_started()["running"] is True

    procs[0].returncode = 0
    closed = host.ensure_started()
    assert closed["running"] is False
    assert closed["dismissed"] is True
    assert host.ensure_started()["running"] is False
    assert host.status()["dismissed"] is True
    assert len(calls) == 1

    reopened = host.reopen()
    assert reopened["running"] is True
    assert reopened["pid"] == 5678
    assert len(calls) == 2


def test_host_reopen_replaces_widget_closed_before_poll():
    calls = []
    procs = [FakeProc(), FakeProc(pid=5678)]

    def fake_popen(command, **kwargs):
        calls.append(command)
        return procs[len(calls) - 1]

    host = VoiceWidgetHost(popen=fake_popen)
    assert host.ensure_started()["running"] is True

    procs[0].returncode = 0
    reopened = host.reopen()
    assert reopened["running"] is True
    assert reopened["pid"] == 5678
    assert len(calls) == 2


def test_middleware_reopens_widget_only_for_voice_auto_start():
    class Host:
        def __init__(self) -> None:
            self.ensured = 0
            self.reopened = 0

        def ensure_started(self) -> None:
            self.ensured += 1

        def reopen(self) -> None:
            self.reopened += 1

    class Ctx:
        def __init__(self, name: str) -> None:
            self.method = "tools/call"
            self.params = {"name": name}

    async def call_next(ctx):
        return ctx.method

    host = Host()
    middleware = widget_activity_middleware(host)
    asyncio.run(middleware(Ctx("voice_auto_status"), call_next))
    asyncio.run(middleware(Ctx("voice_speak"), call_next))
    assert host.ensured == 2
    assert host.reopened == 0
    asyncio.run(middleware(Ctx("voice_auto_start"), call_next))
    assert host.ensured == 2
    assert host.reopened == 1


def test_host_passes_session_identity_to_widget_command():
    calls = []

    def fake_popen(command, **kwargs):
        calls.append(command)
        return FakeProc()

    host = VoiceWidgetHost(
        popen=fake_popen, session_key="alpha123", session_label="say-pilot",
    )
    host.ensure_started()

    command = calls[0]
    assert "--session-key" in command
    assert command[command.index("--session-key") + 1] == "alpha123"
    assert command[command.index("--session-label") + 1] == "say-pilot"


def test_closed_session_stays_dismissed_and_reopens_with_new_owner():
    registry.register("alpha", "thread-a", "旧项目", pid=42)
    registry.mark_closed("alpha")
    registry.write_panel_pid(os.getpid())
    host = VoiceWidgetHost(panel=True, popen=lambda *args, **kwargs: FakeProc())
    args = {"session_key": "alpha", "thread_id": "thread-a", "project": "新项目"}
    assert host.ensure_started(**args).get("dismissed")
    assert host.ensure_started(**args, reopen=True)["running"]
    entry = registry.read_entry("alpha")
    assert not entry["closed"] and entry["pid"] == os.getpid() and entry["project"] == "新项目"


def test_closed_panel_ignores_calls_in_unrelated_threads():
    registry.mark_panel_closed()
    host = VoiceWidgetHost(panel=True, popen=lambda *args, **kwargs: FakeProc())
    assert host.ensure_started(session_key="alpha", thread_id="thread-a")["dismissed"]
    assert not registry.entries()


def test_host_leaves_shared_panel_to_finish_its_own_cleanup():
    host = VoiceWidgetHost(panel=True)
    proc = FakeProc()
    host._process = proc
    registry.write_panel_pid(os.getpid())
    host.ensure_started(session_key="alpha", thread_id="thread-a")
    host.stop()
    assert not registry.entries()
    assert proc.poll() is None


def test_shared_panel_is_reaped_without_further_tool_calls(tmp_path):
    children = []
    signal_file = tmp_path / "done"

    def spawn(command, **kwargs):
        child = subprocess.Popen(command, **kwargs)
        children.append(child)
        return child

    command = [
        sys.executable, "-B", "-c",
        "import os, sys, time, pathlib\n"
        "from say_pilot.voice import registry\n"
        "registry.write_panel_pid(os.getpid())\n"
        "while not pathlib.Path(sys.argv[1]).exists(): time.sleep(0.01)\n",
        str(signal_file),
    ]
    host = VoiceWidgetHost(panel=True, command=command, popen=spawn)
    try:
        assert host.ensure_started(session_key="alpha", thread_id="thread-a")["running"]
        assert registry.panel_pid() == children[0].pid
        signal_file.touch()
        deadline = time.monotonic() + 2
        while children[0].returncode is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert children[0].returncode == 0
    finally:
        signal_file.touch(exist_ok=True)
        for child in children:
            child.wait(timeout=3)
        host.stop()
