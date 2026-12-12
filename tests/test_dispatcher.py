"""坐标注入降级路径 / 三道安全校验的离线验证（假 executor，不产生任何真实输入）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use import dispatcher as disp  # noqa: E402
from computer_use import windows as win_mod  # noqa: E402
from computer_use.dispatcher import Dispatcher  # noqa: E402
from computer_use.resolver import Resolver  # noqa: E402
from computer_use.types import (  # noqa: E402
    ActionResult,
    ComputerUseError,
    ErrorCode,
    Point,
    Rect,
    Role,
    Target,
    TreeSnapshot,
    TreeNode,
    WindowInfo,
)

WIN = WindowInfo(window_id=7, pid=42, app="T", title="t", bounds=Rect(100, 100, 400, 300))


class FakeAx:
    """AX 语义动作替身：按预设结果返回。"""

    def __init__(self, ok: bool):
        self.ok = ok
        self.calls = []

    def execute(self, target, action, value):
        self.calls.append((target.element_id, action))
        return ActionResult(ok=self.ok, element_id=target.element_id, action=action,
                            channel="ax", detail="fake")


class FakeCoord:
    def __init__(self):
        self.points = []

    def execute(self, target, action, value, point, **kw):
        self.points.append((action, point))
        return ActionResult(ok=True, element_id=target.element_id, action=action,
                            channel="vision", injected_point=point)


def _resolver_with_ax_target(monkeypatch, *, label="OK", bounds=Rect(200, 200, 40, 20)):
    r = Resolver()
    node = TreeNode(element_id="e0", role=Role.BUTTON, label=label, bounds=bounds)
    r.load_ax(42, 7, TreeSnapshot(channel="ax", roots=[node], node_count=1), [object()])
    monkeypatch.setattr(r, "_ax_element", lambda scope, eid: object())
    return r


@pytest.fixture
def front(monkeypatch):
    monkeypatch.setattr(win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(win_mod, "is_front_window", lambda wid: True)


# ---------------------------------------------------------------------------


def test_ax_success_stays_on_ax_channel(monkeypatch, front):
    from computer_use.ax import actions as ax_actions

    r = _resolver_with_ax_target(monkeypatch)
    monkeypatch.setattr(ax_actions, "execute", FakeAx(True).execute)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    res = Dispatcher(r).act(42, 7, "e0", "press")
    assert res.channel == "ax" and not res.degraded
    assert coord.points == []  # 没有走到坐标注入


def test_ax_failure_degrades_to_coord_click(monkeypatch, front):
    from computer_use.ax import actions as ax_actions

    r = _resolver_with_ax_target(monkeypatch)
    monkeypatch.setattr(ax_actions, "execute", FakeAx(False).execute)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    res = Dispatcher(r).act(42, 7, "e0", "press")
    assert res.degraded is True
    assert res.channel == "vision"
    # 降级后按 AX bounds 中心投影成点击点
    assert coord.points == [("click", Point(220, 210))]


def test_degrade_without_bounds_raises(monkeypatch, front):
    from computer_use.ax import actions as ax_actions

    r = _resolver_with_ax_target(monkeypatch, bounds=None)
    monkeypatch.setattr(ax_actions, "execute", FakeAx(False).execute)

    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "e0", "press")
    assert ei.value.code == ErrorCode.ACTION_UNSUPPORTED


def test_risky_label_blocked_on_coord_path(monkeypatch, front):
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    r = Resolver()
    r.register_coord(42, 7, [("v1", Role.BUTTON, "删除全部", Rect(200, 200, 40, 20), 0.9)])
    d = Dispatcher(r)

    with pytest.raises(ComputerUseError) as ei:
        d.act(42, 7, "v1", "click")
    assert ei.value.code == ErrorCode.RISKY_BLOCKED

    res = d.act(42, 7, "v1", "click", allow_risky=True)
    assert res.ok and coord.points


def test_click_outside_window_rejected(monkeypatch, front):
    """点在窗口外必须拒绝，且不得注入任何事件。"""
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    r = Resolver()
    # 点在窗口右侧外（窗口 100..500，点 x=540）
    r.register_coord(42, 7, [("v1", Role.BUTTON, "OK", Rect(520, 200, 40, 20), 0.9)])
    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "v1", "click")
    assert ei.value.code == ErrorCode.OUT_OF_BOUNDS
    assert coord.points == []


def test_window_bound_is_checked_before_display(monkeypatch, front):
    """越界点同时越出窗口与显示器时，报错必须指向窗口，不能指向屏幕布局。

    真机复现（文本编辑 TextArea，200 行文档）：AX 边界是整个可滚动文档
    （y=161 高 2800，可视区只有 388pt），中心点 (470, 1561) 既不窗口内也不在
    任何显示器上。先查显示器会返回「不在任何显示器上……注意副屏 origin 可能为负值」，
    把调用方引去查屏幕布局或挪窗口，而真正的解法是换 focus / type_text。
    窗口是比显示器更具体的容器，必须先判。
    """
    import computer_use.screens as screens

    def must_not_be_reached(p, ds=None):
        raise AssertionError("窗口范围都没过，不该再去查显示器")

    monkeypatch.setattr(screens, "display_at", must_not_be_reached)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    r = Resolver()
    # 文本区边界覆盖整个文档：中心点远在窗口（100..500 × 100..400）之外
    r.register_coord(
        42, 7, [("v1", Role.TEXT_AREA, "", Rect(100, 100, 400, 3000), 0.9)]
    )
    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "v1", "click")
    assert ei.value.code == ErrorCode.OUT_OF_BOUNDS
    assert "偏出窗口" in ei.value.message, f"应指向窗口而非屏幕，实际：{ei.value.message}"
    assert "焦点" in (ei.value.hint or "") or "focus" in (ei.value.hint or "")
    assert coord.points == []


def test_click_requires_front_window(monkeypatch):
    """quiet=false 时保持旧语义：非前台直接拒绝（NOT_FRONT_WINDOW）。"""
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(win_mod, "is_front_window", lambda wid: False)

    r = Resolver()
    r.register_coord(42, 7, [("v1", Role.BUTTON, "OK", Rect(200, 200, 40, 20), 0.9)])
    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "v1", "click", quiet=False)
    assert ei.value.code == ErrorCode.NOT_FRONT_WINDOW
    assert coord.points == []


def test_type_text_requires_front_window(monkeypatch):
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)
    monkeypatch.setattr(win_mod, "is_front_window", lambda wid: False)

    r = Resolver()
    r.register_coord(42, 7, [("v1", Role.TEXT_FIELD, "输入框", Rect(200, 200, 40, 20), 0.9)])
    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "v1", "type_text", value="hi", quiet=False)
    assert ei.value.code == ErrorCode.NOT_FRONT_WINDOW


def test_coord_path_rejects_semantic_action(monkeypatch, front):
    r = Resolver()
    r.register_coord(42, 7, [("v1", Role.BUTTON, "OK", Rect(200, 200, 40, 20), 0.9)])
    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "v1", "set_value", value="x")
    assert ei.value.code == ErrorCode.ACTION_UNSUPPORTED


def test_focus_degrades_to_activate_not_click(monkeypatch, front):
    """文本区边界覆盖整个文档，点中心必越界；focus 必须投影成 activate。"""
    from computer_use.ax import actions as ax_actions

    # 仿真实测：文本编辑的 TextArea y=-156 高 3666，窗口只有 418pt 高
    r = _resolver_with_ax_target(monkeypatch, bounds=Rect(177, -156, 646, 3666.5))
    monkeypatch.setattr(ax_actions, "execute", FakeAx(False).execute)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    res = Dispatcher(r).act(42, 7, "e0", "focus")
    assert res.ok and res.degraded is True
    # activate 不传坐标，也不会因越界被拒
    assert coord.points == [("activate", Point(0, 0))]


def test_set_value_degrade_is_rejected_with_actionable_hint(monkeypatch, front):
    """set_value 在坐标层没有等价物（粘贴 ≠ 赋值），必须明确报错而不是偷偷点一下。"""
    from computer_use.ax import actions as ax_actions

    r = _resolver_with_ax_target(monkeypatch)
    monkeypatch.setattr(ax_actions, "execute", FakeAx(False).execute)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "e0", "set_value", value="x")
    assert ei.value.code == ErrorCode.ACTION_UNSUPPORTED
    assert "type_text" in (ei.value.hint or "")
    assert coord.points == []


def test_ax_target_accepts_keyboard_actions(monkeypatch, front):
    """AX 元素 + 键盘动作（type_text / key_press）必须走键盘通道，不能报「通道不匹配」。

    真机上复现过：对 TextArea（kind="ax"）直接 type_text，旧代码先尝试 AX 语义动作，
    失败后报「动作 type_text 与通道 ax 不匹配」，把排查方向引到「元素不是 AX」，
    实际原因是动作本身就不该走 AX。
    """
    r = _resolver_with_ax_target(monkeypatch)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    res = Dispatcher(r).act(42, 7, "e0", "type_text", value="hi")
    assert res.ok and res.channel == "vision"
    assert coord.points == [("type_text", Point(0, 0))]


def test_ax_target_key_press_bypasses_ax(monkeypatch, front):
    from computer_use.ax import actions as ax_actions

    r = _resolver_with_ax_target(monkeypatch)
    ax = FakeAx(True)  # 即便 AX 侧能"成功"，key_press 也不该走它
    monkeypatch.setattr(ax_actions, "execute", ax.execute)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    Dispatcher(r).act(42, 7, "e0", "key_press", value="cmd+s")
    assert ax.calls == []
    assert coord.points == [("key_press", Point(0, 0))]


def test_injected_point_is_auditable(monkeypatch, front):
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)
    r = Resolver()
    r.register_coord(42, 7, [("v1", Role.BUTTON, "OK", Rect(200, 200, 40, 20), 0.9)])
    res = Dispatcher(r).act(42, 7, "v1", "click")
    assert res.to_dict()["injected_point"] == {"x": 220.0, "y": 210.0}


# ---------------------------------------------------------------------------
# AX 元素 + 鼠标类注入动作
# ---------------------------------------------------------------------------


@pytest.fixture
def screen(monkeypatch):
    """固定一块 3360×2100（逻辑 1680×1050）的主屏，脏掉真实显示器枚举。"""
    import computer_use.screens as screens

    class _D:
        display_id = 1
        scale = 2.0

    monkeypatch.setattr(screens, "display_at", lambda p, ds=None: _D())
    return _D()


@pytest.mark.parametrize("action", ["click", "right_click", "double_click", "middle_click", "triple_click", "scroll", "drag"])
def test_ax_target_accepts_pointer_actions(monkeypatch, front, screen, action):
    """AX 元素 + 鼠标类动作必须投影成坐标目标，不能报「与通道 ax 不匹配」。

    真机上的现实场景：某个控件 ``AXPress`` 无响应（自绘控件 / 被遮挡），
    调用方自然想改用真实鼠标点它。旧代码把这类请求当成「动作与通道不匹配」，
    调用方会以为「这个元素不是 AX 的」，反复重取树也永远不会成功。
    """
    r = _resolver_with_ax_target(monkeypatch)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)
    value = "300,300" if action == "drag" else ("down" if action == "scroll" else None)

    res = Dispatcher(r).act(42, 7, "e0", action, value=value, quiet=False)
    assert res.ok and res.channel == "vision"
    # 不是降级：动作本来就走注入通道，标记 degraded 会让调用方以为 AX 坏了
    assert res.degraded is False
    assert coord.points == [(action, Point(220, 210))]


def test_ax_target_pointer_action_without_bounds_raises(monkeypatch, front, screen):
    """无边界就没坐标可注入，必须报错并指向可用的替代手段。"""
    r = _resolver_with_ax_target(monkeypatch, bounds=None)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(42, 7, "e0", "click", quiet=False)
    assert ei.value.code == ErrorCode.ACTION_UNSUPPORTED
    assert "边界" in ei.value.message
    assert coord.points == []


def test_ax_target_pointer_action_does_not_call_ax(monkeypatch, front, screen):
    """鼠标类动作不能在 AX 侧先试一次：``press`` 与 ``click`` 副作用不同，
    拿 AXPress 顶替 click 会改变行为（例如只高亮不弹出菜单）。"""
    from computer_use.ax import actions as ax_actions

    r = _resolver_with_ax_target(monkeypatch)
    ax = FakeAx(True)
    monkeypatch.setattr(ax_actions, "execute", ax.execute)
    coord = FakeCoord()
    monkeypatch.setattr("computer_use.vision.coords.execute", coord.execute)

    Dispatcher(r).act(42, 7, "e0", "click", quiet=False)
    assert ax.calls == []
