"""``SayPilot.wait_change`` 的工具层契约。

底层 ``ax.observer`` 已有独立单测，这里只验证参数拼装与错误包装：
window_id → pid 反查、默认通知集不含 AXValueChanged、缺参报错。
"""

from __future__ import annotations

import pytest

from say_pilot import mcp_server
from say_pilot.types import SayPilotError, ErrorCode


@pytest.fixture
def captured(monkeypatch):
    """拦住真正的 AXObserver，记录传下去的参数。"""
    calls: list[dict] = []

    def fake(pid, element=None, timeout=3.0, notifications=None, abort_check=None):
        calls.append({
            "pid": pid,
            "timeout": timeout,
            "notifications": tuple(notifications or ()),
            "abort_check": abort_check,
        })
        return {"pid": pid, "registered": 1, "timed_out": False, "count": 0, "changes": []}

    monkeypatch.setattr(mcp_server.ax_observer, "wait_change", fake)
    monkeypatch.setattr(
        mcp_server.win_mod, "get_window", lambda wid: type("W", (), {"pid": 4321, "window_id": wid})()
    )
    return calls


def test_window_id_resolves_pid(captured):
    out = mcp_server.SayPilot().wait_change(window_id=777, timeout=1.5)
    assert out["pid"] == 4321
    assert captured[0]["pid"] == 4321
    assert captured[0]["timeout"] == 1.5
    assert callable(captured[0]["abort_check"])


def test_pid_passthrough(captured):
    mcp_server.SayPilot().wait_change(pid=999)
    assert captured[0]["pid"] == 999


def test_default_notifications_exclude_value_changed():
    """AXValueChanged 会在滚动时光速触发，必须排除在默认集之外。"""
    assert "AXValueChanged" not in mcp_server._WAIT_NOTIFICATIONS
    assert "AXWindowResized" in mcp_server._WAIT_NOTIFICATIONS


def test_default_timeout_is_bounded(captured):
    mcp_server.SayPilot().wait_change(pid=1)
    assert 0 < captured[0]["timeout"] <= 3.0


def test_custom_notifications_override(captured):
    mcp_server.SayPilot().wait_change(pid=1, notifications=["AXTitleChanged"])
    assert captured[0]["notifications"] == ("AXTitleChanged",)


def test_missing_target_raises(captured):
    with pytest.raises(SayPilotError) as ei:
        mcp_server.SayPilot().wait_change()
    assert ei.value.code is ErrorCode.UNRESOLVABLE
    assert not captured
