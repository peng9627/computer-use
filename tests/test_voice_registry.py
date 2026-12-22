"""会话注册表和 MCP thread 隔离。"""

from __future__ import annotations

import asyncio
import os

import pytest

from computer_use.voice import registry
from computer_use.voice import session as voice_session
from computer_use.voice.widget_host import widget_activity_middleware, widget_command


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPUTER_USE_CONFIG", str(tmp_path / "computer-use-mcp.conf"))


def test_register_keeps_same_project_threads_as_separate_rows(monkeypatch):
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: int(pid) in {101, 102})

    assert registry.register("alpha", "thread-a", "demo", pid=101) is True
    assert registry.register("beta", "thread-b", "demo", pid=102) is True

    rows = registry.visible_sessions()

    assert [row["session_key"] for row in rows] == ["alpha", "beta"]
    assert {row["thread_id"] for row in rows} == {"thread-a", "thread-b"}
    assert {row["project"] for row in rows} == {"demo"}


def test_closed_row_stays_hidden_until_reopened(monkeypatch):
    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: True)
    registry.register("alpha", "thread-a", "demo", pid=101)
    registry.mark_closed("alpha")

    assert registry.visible_sessions() == []
    assert registry.reopen_session("alpha") is True
    assert registry.visible_sessions()[0]["session_key"] == "alpha"


def test_dead_host_is_pruned(monkeypatch):
    registry.register("alpha", "thread-a", "demo", pid=101)
    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: False)

    registry.prune_dead()

    assert registry.entries() == []


def test_panel_pid_uses_heartbeat_and_process_liveness(monkeypatch):
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: int(pid) == os.getpid())
    registry.write_panel_pid(os.getpid())
    assert registry.panel_pid() == os.getpid()

    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: False)
    assert registry.panel_pid() is None


def test_thread_context_is_extracted_and_scoped():
    meta = {"threadId": "thread-a", "sessionId": "session-a"}
    assert voice_session.extract_thread_id(meta) == "thread-a"
    assert voice_session.session_key_for("thread-a") != voice_session.session_key_for("thread-b")

    token = voice_session.set_current_thread_id("thread-a")
    try:
        assert voice_session.current_thread_id() == "thread-a"
    finally:
        voice_session.reset_current_thread_id(token)
    assert voice_session.current_thread_id() is None


def test_middleware_passes_request_thread_to_tools():
    class Host:
        def __init__(self):
            self.calls = []

        def ensure_started(self, **kwargs):
            self.calls.append(kwargs)

    class Context:
        method = "tools/call"
        params = {"name": "voice_auto_status"}
        meta = {"threadId": "thread-a"}

    host = Host()
    middleware = widget_activity_middleware(host)

    async def call_next(_ctx):
        return voice_session.current_thread_id()

    result = asyncio.run(middleware(Context(), call_next))

    assert result == "thread-a"
    assert host.calls[0]["thread_id"] == "thread-a"
    assert host.calls[0]["session_key"] == voice_session.session_key_for("thread-a")


def test_panel_widget_command_is_shared_and_hidden_session_arguments_remain_supported():
    assert widget_command()[-1] == "--panel"
    assert "--panel" not in widget_command(panel=False)
    command = widget_command(panel=False, session_key="alpha", session_label="demo")
    assert "--session-key" in command and "--session-label" in command
