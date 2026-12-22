"""MCP 会话按需管理悬浮语音窗的生命周期。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

from computer_use.voice.widget_host import VoiceWidgetHost, widget_activity_middleware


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
    assert command == [sys.executable, "-m", "computer_use.voice", "widget", "--managed"]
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
