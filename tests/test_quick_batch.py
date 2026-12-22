"""quick / act_sequence 的接线测试：用假 dispatcher 验证路由与边界。"""

from __future__ import annotations

import pytest

from computer_use import mcp_server
from computer_use.mcp_server import ComputerUse
from computer_use.types import (
    ActionResult,
    ComputerUseError,
    ErrorCode,
    Point,
    Rect,
    WindowInfo,
)


def _action_result(target, action):
    return ActionResult(ok=True, element_id=target.element_id, action=action,
                        channel="vision", elapsed_ms=1.0)


@pytest.fixture
def cu(monkeypatch):
    instance = ComputerUse()
    win = WindowInfo(window_id=101, pid=42, app="Notes", title="T",
                     bounds=Rect(0, 0, 800, 600))
    monkeypatch.setattr(mcp_server.win_mod, "frontmost_window", lambda: win)
    monkeypatch.setattr(mcp_server.win_mod, "get_window", lambda wid: win)
    monkeypatch.setattr(instance, "_pid_is_browser", lambda pid: False)
    calls: list[dict] = []

    def fake_dispatch(target, pid, window_id, action, value=None,
                      allow_risky=False, verify=False, quiet=True):
        calls.append({"target": target, "pid": pid, "window_id": window_id,
                      "action": action, "value": value,
                      "allow_risky": allow_risky, "quiet": quiet})
        return _action_result(target, action)

    monkeypatch.setattr(instance.dispatcher, "dispatch", fake_dispatch)
    instance.calls = calls
    return instance


def test_quick_scroll_runs_through_dispatcher(cu):
    out = cu.quick("向下滚动三行")
    assert out["matched"] and out["ok"]
    call = cu.calls[0]
    assert (call["action"], call["value"]) == ("scroll", "down:3")
    assert call["window_id"] == 101 and call["pid"] == 42
    target = call["target"]
    assert target.channel == "vision" and target.bounds == Rect(0, 0, 800, 600)
    assert target.label == "向下滚动三行"


def test_quick_unmatched_does_not_touch_the_system(cu):
    out = cu.quick("打开设置并关闭深色模式")
    assert out["matched"] is False
    assert cu.calls == []


def test_quick_unmatched_does_not_require_a_frontmost_window(cu, monkeypatch):
    monkeypatch.setattr(mcp_server.win_mod, "frontmost_window", lambda: None)
    out = cu.quick("打开设置并关闭深色模式")
    assert out["matched"] is False
    assert cu.calls == []


def test_quick_repeat_halves_and_expires(cu, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: now[0])
    cu.quick("scroll down 4")
    now[0] += 5
    full = cu.quick("再来一次")
    assert full["matched"] and full["value"] == "down:4"
    half = cu.quick("a little more")
    assert half["matched"] and half["value"] == "down:2"
    now[0] += 16
    assert cu.quick("again")["matched"] is False


def test_quick_browser_shortcut_needs_a_browser(cu, monkeypatch):
    assert cu.quick("find")["matched"] is False
    monkeypatch.setattr(cu, "_pid_is_browser", lambda pid: True)
    out = cu.quick("find")
    assert out["matched"] and out["value"] == "cmd+f"
    assert cu.calls[-1]["action"] == "key_press"


def test_quick_click_targets_pointer_not_window_center(cu, monkeypatch):
    monkeypatch.setattr(mcp_server.coords, "pointer_position", lambda: Point(120, 240))
    cu.quick("click")
    bounds = cu.calls[-1]["target"].bounds
    assert (bounds.x + bounds.width / 2, bounds.y + bounds.height / 2) == (120, 240)
    assert cu.calls[-1]["action"] == "click"


def test_quick_click_without_pointer_is_refused(cu, monkeypatch):
    monkeypatch.setattr(mcp_server.coords, "pointer_position", lambda: None)
    with pytest.raises(ComputerUseError) as e:
        cu.quick("click")
    assert e.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert cu.calls == []


def test_quick_passes_safety_flags_and_propagates_blocks(cu, monkeypatch):
    def blocked(*a, **kw):
        assert kw["allow_risky"] is False
        raise ComputerUseError(ErrorCode.RISKY_BLOCKED, "命中危险语义")

    monkeypatch.setattr(cu.dispatcher, "dispatch", blocked)
    with pytest.raises(ComputerUseError) as e:
        cu.quick("type hello")
    assert e.value.code is ErrorCode.RISKY_BLOCKED


def test_sequence_runs_quick_and_element_steps(cu, monkeypatch):
    def fake_act(element_id, action, **kw):
        cu.calls.append({"element_id": element_id, "action": action, **kw})
        return {"ok": True, "action": action}

    monkeypatch.setattr(cu, "act", fake_act)
    out = cu.act_sequence([
        {"text": "scroll down"},
        {"element_id": "e1", "action": "press"},
    ])
    assert out["ok"] and out["executed"] == 2 and out["stopped_early"] is False
    assert out["steps"][0]["kind"] == "quick"
    assert out["steps"][1]["kind"] == "act"
    assert any(c.get("element_id") == "e1" for c in cu.calls)


def test_sequence_stops_on_first_failure(cu, monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(cu, "act", lambda eid, act, **kw: called.append(eid) or {"ok": True})
    out = cu.act_sequence([
        {"text": "帮我写一份报告"},        # 未命中本地快命令 → 失败
        {"element_id": "e2", "action": "press"},
    ])
    assert out["ok"] is False
    assert out["executed"] == 1 and out["stopped_early"] is True
    assert called == []


def test_sequence_catches_blocked_error_and_continues_if_asked(cu, monkeypatch):
    def blocked(eid, act, **kw):
        raise ComputerUseError(ErrorCode.RISKY_BLOCKED, "危险")

    monkeypatch.setattr(cu, "act", blocked)
    out = cu.act_sequence([{"element_id": "e1", "action": "press"}],
                          stop_on_error=False)
    entry = out["steps"][0]
    assert entry["ok"] is False and entry["error"] == "RISKY_BLOCKED"
    assert out["stopped_early"] is False


def test_sequence_rejects_empty_and_oversized(cu):
    with pytest.raises(ComputerUseError):
        cu.act_sequence([])
    with pytest.raises(ComputerUseError):
        cu.act_sequence([{"text": "scroll down"}] * (mcp_server.MAX_SEQUENCE_STEPS + 1))


def test_sequence_attaches_snapshot_without_transport_paths(cu, monkeypatch):
    monkeypatch.setattr(cu, "get_ui_tree", lambda **kw: {
        "channel": "ax", "nodes": [], "image_path": "/tmp/x.png", "q": kw.get("query")
    })
    out = cu.act_sequence([{"text": "scroll down"}],
                          observe_window_id=101, observe_query="保存")
    assert "snapshot" in out and "image_path" not in out["snapshot"]
    assert out["snapshot"]["q"] == "保存"
