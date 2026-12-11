"""审计接线 + drag 端点校验的离线单测。

两件事都在 dispatcher 层，且都只有「接线错了才会出事」的特征：
审计少写一条，事后追不了责；drag 只校验起点，跨屏拖拽会静默丢掉后半段。
"""

from __future__ import annotations

import json

import pytest

from computer_use import audit
from computer_use import dispatcher as disp_mod
from computer_use.types import ActionResult, ComputerUseError, ErrorCode, Rect, Role, Target, WindowInfo

WIN = WindowInfo(7, 42, "App", "t", Rect(0, 0, 800, 600))


class _Resolver:
    def __init__(self, target):
        self._t = target

    def resolve(self, pid, window_id, element_id):
        return self._t


def _coord_target(label="OK", bounds=Rect(100, 100, 80, 40)) -> Target:
    return Target(kind="coord", element_id="v1", role=Role.BUTTON, label=label,
                  bounds=bounds, channel="vision", confidence=0.9)


@pytest.fixture
def env(monkeypatch, tmp_path):
    import computer_use.screens as screens
    import computer_use.vision.coords as coords
    import computer_use.vision.diff as diff

    audit_file = tmp_path / "audit.jsonl"
    monkeypatch.setenv(audit.ENV_PATH, str(audit_file))
    monkeypatch.delenv(audit.ENV_DISABLE, raising=False)

    monkeypatch.setattr(disp_mod.win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(disp_mod.Dispatcher, "_assert_front", lambda self, wid: None)
    monkeypatch.setattr(screens, "display_at", lambda p, ds=None: _Display())
    monkeypatch.setattr(diff, "take_before", lambda wid, size=None: None)
    monkeypatch.setattr(diff, "cleanup", lambda b: None)

    calls = []

    def fake_execute(target, action, value, point, **kw):
        calls.append((action, value, point))
        return ActionResult(ok=True, element_id=target.element_id, action=action,
                            channel="vision", injected_point=point)

    monkeypatch.setattr(coords, "execute", fake_execute)
    return {"audit": audit_file, "calls": calls}


class _Display:
    display_id = 1
    scale = 2.0


def _dispatch(target, action="click", value=None, allow_risky=False, quiet=False):
    d = disp_mod.Dispatcher(_Resolver(target))
    return d.dispatch(target, 42, 7, action, value, allow_risky, False, quiet)


def _rows(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# --------------------------------------------------------------------------
# 审计
# --------------------------------------------------------------------------


def test_successful_action_writes_attempt_and_done(env):
    _dispatch(_coord_target())
    rows = _rows(env["audit"])
    assert [r["event"] for r in rows] == ["attempt", "done"]
    assert rows[0]["action"] == "click" and rows[0]["pid"] == 42
    assert rows[1]["ok"] is True and rows[1]["channel"] == "vision"


def test_blocked_action_is_recorded_before_raise(env):
    """被安全闸门拦下的动作才是最需要追溯的，绝不能只在成功路径留痕。"""
    target = _coord_target("Delete all")
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(target)
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    rows = _rows(env["audit"])
    assert [r["event"] for r in rows] == ["attempt", "blocked"]
    assert rows[1]["error"] == str(ErrorCode.RISKY_BLOCKED)


def test_typed_value_is_redacted(env):
    """审计记「对哪个元素做了什么」，不记「输入了什么」——密码不能落盘。"""
    _dispatch(_coord_target(), action="type_text", value="我的密码 hunter2")
    rows = _rows(env["audit"])
    assert rows[0]["value"] == "<redacted>"
    assert "hunter2" not in env["audit"].read_text(encoding="utf-8")


def test_non_secret_value_is_kept(env):
    """key_press 的 value 是键名，不含用户内容，保留才有诊断价值。"""
    _dispatch(_coord_target(), action="key_press", value="cmd+s")
    assert _rows(env["audit"])[0]["value"] == "cmd+s"


def test_audit_target_unwritable_does_not_break_action(env, monkeypatch, tmp_path):
    """真实故障场景：审计路径不可写（磁盘满 / 目录只读），动作必须照常执行。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv(audit.ENV_PATH, str(blocker / "nest" / "audit.jsonl"))
    res = _dispatch(_coord_target())
    assert res.ok


# --------------------------------------------------------------------------
# drag 端点校验
# --------------------------------------------------------------------------


def test_drag_passes_endpoint_to_executor(env):
    res = _dispatch(_coord_target(), action="drag", value="300,400")
    assert res.ok
    action, value, _ = env["calls"][-1]
    assert action == "drag" and value == "300,400"


def test_drag_rejects_endpoint_outside_window(env):
    """只校验起点时，拖到窗口外会静默丢失后半段轨迹，且不报错。"""
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_coord_target(), action="drag", value="9999,9999")
    assert ei.value.code is ErrorCode.OUT_OF_BOUNDS
    assert "拖拽终点" in ei.value.message
    assert env["calls"] == [], "校验失败不得注入任何事件"


def test_drag_rejects_missing_endpoint(env):
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_coord_target(), action="drag", value=None)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_drag_rejects_endpoint_in_screen_gap(env, monkeypatch):
    """副屏斜挂时屏幕之间有空隙：终点落进去必须报错而不是被事件系统吞掉。"""
    import computer_use.screens as screens

    def strict(p, ds=None):
        if p.x > 700:
            raise ComputerUseError(ErrorCode.OUT_OF_BOUNDS, "不在任何显示器范围内")
        return _Display()

    monkeypatch.setattr(screens, "display_at", strict)
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_coord_target(), action="drag", value="750,300")
    assert ei.value.code is ErrorCode.OUT_OF_BOUNDS
    assert "显示器" in ei.value.message
