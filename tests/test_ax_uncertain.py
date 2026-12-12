"""AX 动作三态：成功 / 明确拒绝 / 结果不确定。

为什么这件事必须钉住：``perform`` 早期把所有失败压成 ``False``，dispatcher 拿到
``False`` 立即把 press 降级成 click。而 ``kAXErrorCannotComplete``（-25204，消息
超时）意味着**动作可能已经在应用侧执行完**——再补一次点击就是重复提交。

三态的分工：

* ``ok``  —— 明确被拒绝，动作确定没发生，可以安全降级或重试；
* ``refused`` —— 同上，内部态；
* ``uncertain`` —— 动作已发出但没拿到回执，``ok=True`` + ``uncertain=True``，
  dispatcher **不降级**、不重试，如实交回「请先重新观察」。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use import dispatcher as disp  # noqa: E402
from computer_use import windows as win_mod  # noqa: E402
from computer_use.ax import actions as ax_actions  # noqa: E402
from computer_use.dispatcher import Dispatcher  # noqa: E402
from computer_use.resolver import Resolver  # noqa: E402
from computer_use.types import (  # noqa: E402
    ActionResult,
    Point,
    Rect,
    Role,
    Target,
    TreeSnapshot,
    TreeNode,
    WindowInfo,
)

WIN = WindowInfo(window_id=7, pid=42, app="T", title="t", bounds=Rect(100, 100, 400, 300))

#: pyobjc 下 AXError 常量。手写数值而不是 import ApplicationServices：
#: 这些是稳定的 ABI 常量，而离线环境里根本没有那个模块。
ERR_OK = 0
ERR_CANNOT_COMPLETE = -25204
ERR_FAILURE = -25200
ERR_ACTION_UNSUPPORTED = -25206
ERR_INVALID_ELEMENT = -25202


class _FakeAS:
    """只实现 ``execute`` 需要的两个入口。"""

    def __init__(self, codes: list[int]) -> None:
        self.codes = list(codes)
        self.performed: list[str] = []
        self.set_attrs: list[tuple[str, object]] = []

    def _next(self) -> int:
        # 用尽后一直返回最后一个：用例里「AXPress 拒绝、AXConfirm 超时」这种
        # 组合只需要两个码，不该因为多问一次就炸在 IndexError 上。
        return self.codes.pop(0) if len(self.codes) > 1 else self.codes[0]

    def AXUIElementPerformAction(self, el, name):  # noqa: N802 - 保持 API 原名
        self.performed.append(name)
        return self._next()

    def AXUIElementSetAttributeValue(self, el, attr, value):  # noqa: N802
        self.set_attrs.append((attr, value))
        return self._next()


@pytest.fixture
def fake_as(monkeypatch):
    """替换 ``ax.actions._AS``：让三态判定完全离线。"""

    def install(codes: list[int]) -> _FakeAS:
        obj = _FakeAS(codes)
        monkeypatch.setattr(ax_actions, "_AS", lambda: obj)
        return obj

    return install


def _ax_target(monkeypatch) -> Target:
    """造一个 AX 目标并让 resolver 能反查出 native 引用。"""
    r = Resolver()
    # 标签不能用「提交/删除」这类危险语义：坐标降级路径会在注入前拦下它。
    node = TreeNode(element_id="e0", role=Role.BUTTON, label="详情", bounds=Rect(200, 200, 40, 20))
    r.load_ax(42, 7, TreeSnapshot(channel="ax", roots=[node], node_count=1), [object()])
    monkeypatch.setattr(r, "_ax_element", lambda scope, eid: object())
    monkeypatch.setattr(win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(win_mod, "is_front_window", lambda wid: True)
    return r.resolve(42, 7, "e0")


# ---------------------------------------------------------------------------
# 单动作层：错误码 → 三态
# ---------------------------------------------------------------------------


def test_success_is_ok_and_not_uncertain(fake_as):
    fake_as([ERR_OK])
    res = ax_actions.execute(Target(kind="ax", element_id="e0", role=Role.BUTTON, native=object()), "press", None)
    assert res.ok is True
    assert res.uncertain is False
    assert res.detail == "AXPress"


def test_action_unsupported_is_a_clean_refusal(fake_as):
    """明确拒绝要报 ``ok=False``：这时降级成点击是安全且必要的。"""
    fake_as([ERR_ACTION_UNSUPPORTED])
    res = ax_actions.execute(Target(kind="ax", element_id="e0", role=Role.BUTTON, native=object()), "press", None)
    assert res.ok is False
    assert res.uncertain is False


@pytest.mark.parametrize("code", [ERR_CANNOT_COMPLETE, ERR_FAILURE])
def test_timeout_and_failure_are_uncertain(fake_as, code):
    """超时/系统失败都是「可能已生效」，绝不能报成失败。"""
    fake_as([code])
    res = ax_actions.execute(Target(kind="ax", element_id="e0", role=Role.BUTTON, native=object()), "press", None)
    assert res.ok is True, "报 ok=False 会直接诱发调用方重试"
    assert res.uncertain is True
    assert "可能已生效" in res.detail


def test_uncertain_press_does_not_try_confirm(fake_as):
    """AXPress 超时后**不能**再试 AXConfirm：那是对同一个按钮再按一次。"""
    as_obj = fake_as([ERR_CANNOT_COMPLETE])
    ax_actions.execute(Target(kind="ax", element_id="e0", role=Role.BUTTON, native=object()), "press", None)
    assert as_obj.performed == ["AXPress"], f"实际试了 {as_obj.performed}"


def test_refused_press_falls_through_to_confirm(fake_as):
    """AXPress 明确不支持时才轮到 AXConfirm，顺序不能反。"""
    as_obj = fake_as([ERR_ACTION_UNSUPPORTED, ERR_OK])
    res = ax_actions.execute(Target(kind="ax", element_id="e0", role=Role.BUTTON, native=object()), "press", None)
    assert as_obj.performed == ["AXPress", "AXConfirm"]
    assert res.ok is True and res.uncertain is False


def test_exception_in_framework_is_uncertain(fake_as, monkeypatch):
    """pyobjc 抛异常同样分不清「没送达」与「没回执」，按不确定处理。"""

    class _Boom:
        def AXUIElementPerformAction(self, el, name):  # noqa: N802
            raise RuntimeError("CFMessagePort timeout")

    monkeypatch.setattr(ax_actions, "_AS", lambda: _Boom())
    res = ax_actions.execute(Target(kind="ax", element_id="e0", role=Role.BUTTON, native=object()), "press", None)
    assert res.ok is True and res.uncertain is True


def test_set_value_uncertain_detail_says_value_may_be_written(fake_as):
    fake_as([ERR_CANNOT_COMPLETE])
    t = Target(kind="ax", element_id="e0", role=Role.TEXT_FIELD, native=object())
    res = ax_actions.execute(t, "set_value", "hello")
    assert res.uncertain is True
    assert "值可能已写入" in res.detail


# ---------------------------------------------------------------------------
# 分发层：不确定绝不降级
# ---------------------------------------------------------------------------


def _fake_ax_uncertain(target, action, value):
    return ActionResult(ok=True, element_id=target.element_id, action=action,
                        channel="ax", detail="AXPress 未收到回执", uncertain=True)


def _fake_ax_refused(target, action, value):
    return ActionResult(ok=False, element_id=target.element_id, action=action,
                        channel="ax", detail="AXPress 失败")


class _CoordSpy:
    def __init__(self):
        self.points: list[Point] = []

    def execute(self, target, action, value, point, **kw):
        self.points.append(point)
        return ActionResult(ok=True, element_id=target.element_id, action=action,
                            channel="vision", injected_point=point)


def test_dispatcher_does_not_degrade_on_uncertain(tmp_path, monkeypatch):
    """这是整条改造的核心断言：不确定 → 不能补一次点击。"""
    monkeypatch.setenv("COMPUTER_USE_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    target = _ax_target(monkeypatch)
    monkeypatch.setattr(ax_actions, "execute", _fake_ax_uncertain)
    spy = _CoordSpy()
    # dispatcher 在 _coord 内部 `from .vision import coords`，所以必须替换模块属性。
    from computer_use.vision import coords as coords_mod

    monkeypatch.setattr(coords_mod, "execute", spy.execute)

    d = Dispatcher(Resolver())
    res = d.dispatch(target, 42, 7, "press", quiet=False)

    assert res.ok is True and res.uncertain is True
    assert res.degraded is False
    assert "不确定" in res.detail
    assert spy.points == [], "不确定的动作绝不能再注入一次鼠标事件"


def test_dispatcher_still_degrades_on_clean_refusal(tmp_path, monkeypatch):
    """明确拒绝的降级链不能被上面那条改动带死。"""
    monkeypatch.setenv("COMPUTER_USE_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    target = _ax_target(monkeypatch)
    monkeypatch.setattr(ax_actions, "execute", _fake_ax_refused)

    from computer_use.vision import coords as coords_mod

    spy = _CoordSpy()
    monkeypatch.setattr(coords_mod, "execute", spy.execute)

    d = Dispatcher(Resolver())
    res = d.dispatch(target, 42, 7, "press", quiet=False)

    assert res.degraded is True
    assert spy.points == [Point(220.0, 210.0)]


def test_audit_records_uncertain_flag(tmp_path, monkeypatch):
    """事后复盘「为什么提交了两次」时，ok=true 会掩盖那次超时。"""
    log = tmp_path / "audit.jsonl"
    monkeypatch.setenv("COMPUTER_USE_AUDIT_FILE", str(log))
    target = _ax_target(monkeypatch)
    monkeypatch.setattr(ax_actions, "execute", _fake_ax_uncertain)

    Dispatcher(Resolver()).dispatch(target, 42, 7, "press", quiet=False)

    import json

    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    uncertain = [e for e in events if e["event"] == "uncertain"]
    assert uncertain, f"没有 uncertain 事件：{events}"
    assert uncertain[0]["action"] == "press"
