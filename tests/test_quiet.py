"""安静模式闸门（quiet）单测。

设计判据是「这次动作会不会**改变**当前前台窗口」，不是「目标窗口是不是前台」。
这条区别是本文件所有用例的主线：

- 目标已是前台 → 动作不改变前台 → 放行（用户本来就在用这个窗口）
- 目标不是前台 + 需要前景事件 → 必须切台 → 拒绝
- AX 语义动作 / activate → 走 IPC，不碰前台 → 永远放行
"""

from __future__ import annotations

import pytest

from computer_use import dispatcher as disp_mod
from computer_use.dispatcher import Dispatcher
from computer_use.types import (
    ActionResult,
    ComputerUseError,
    ErrorCode,
    Point,
    Rect,
    Role,
    Target,
    WindowInfo,
)

WIN = WindowInfo(7, 42, "App", "t", Rect(0, 0, 800, 600))


class _Resolver:
    def __init__(self, target):
        self._t = target

    def resolve(self, pid, window_id, element_id):
        return self._t


def _coord_target(label="OK", bounds=Rect(100, 100, 80, 40)) -> Target:
    return Target(kind="coord", element_id="v1", role=Role.BUTTON, label=label,
                  bounds=bounds, channel="vision", confidence=0.9)


def _ax_target(label="OK") -> Target:
    return Target(kind="ax", element_id="e0", role=Role.BUTTON, label=label,
                  bounds=Rect(100, 100, 80, 40))


@pytest.fixture
def env(monkeypatch):
    """替换外部世界：窗口查询、显示器、坐标执行、AX 执行、diff 全部可控。"""
    import computer_use.ax.actions as ax_actions
    import computer_use.screens as screens
    import computer_use.vision.coords as coords
    import computer_use.vision.diff as diff

    monkeypatch.setattr(disp_mod.win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(screens, "display_at", lambda p, ds=None: _Display())
    monkeypatch.setattr(diff, "take_before", lambda wid, size=None: None)
    monkeypatch.setattr(diff, "cleanup", lambda b: None)

    calls = {"coord": [], "ax": []}

    def fake_coord(target, action, value, point, **kw):
        calls["coord"].append((action, point))
        return ActionResult(ok=True, element_id=target.element_id,
                            action=action, channel="vision", injected_point=point)

    def fake_ax(target, action, value):
        calls["ax"].append((action, value))
        return ActionResult(ok=True, element_id=target.element_id,
                            action=action, channel="ax")

    monkeypatch.setattr(coords, "execute", fake_coord)
    monkeypatch.setattr(ax_actions, "execute", fake_ax)
    return calls


class _Display:
    display_id = 1
    scale = 2.0


def _run(target, action="click", *, quiet=True, value=None, pid=42, window_id=7):
    """前台状态由各用例自己 monkeypatch，这里不再覆盖（否则会盖掉用例的设置）。"""
    return Dispatcher(_Resolver(target)).dispatch(
        target, pid, window_id, action, value, False, False, quiet
    )


# --------------------------------------------------------------------------
# 拒绝：需要切台
# --------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["click", "right_click", "double_click", "middle_click", "triple_click", "scroll", "type_text"])
def test_foreground_actions_are_blocked_when_not_front(env, monkeypatch, action):
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), action, value="x")
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE
    assert env["coord"] == [], "被拒的动作绝不能已经注入出去"


def test_rejection_explains_the_way_out(env, monkeypatch):
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), "click")
    hint = ei.value.hint or ""
    # 提示必须给出实际可行的替代方案，否则调用方只会反复重试同一个动作
    assert "ax" in hint.lower()
    assert "quiet" in hint.lower()


def test_key_press_is_blocked_when_not_front(env, monkeypatch):
    """键盘事件同样由前台应用接收，不该被当成「不需要前台」的动作。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), "key_press", value="cmd+c")
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE


# --------------------------------------------------------------------------
# 放行：不改变前台
# --------------------------------------------------------------------------


def test_action_on_already_front_window_is_allowed(env, monkeypatch):
    """用户正在用这个窗口：点它不打扰任何人，quiet 不该误伤。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: True)
    res = _run(_coord_target(), "click")
    assert res.ok
    assert env["coord"] == [("click", Point(140, 120))]


@pytest.mark.parametrize("action", ["press", "set_value", "focus", "increment", "decrement"])
def test_ax_semantic_actions_never_require_front(env, monkeypatch, action):
    """语义动作走 AX IPC，不经过前台应用，永远不打扰用户。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    res = _run(_ax_target(), action, value="x")
    assert res.ok and res.channel == "ax"
    assert env["coord"] == []


def test_activate_never_requires_front(env, monkeypatch):
    """activate 是 AXRaise，只在本应用内把窗口提到最前，不切换前台应用。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    res = _run(_coord_target(), "activate", window_id=None)
    assert res.ok


def test_quiet_false_restores_old_behavior(env, monkeypatch):
    """显式 quiet=false 时退回「要求前台」的旧语义，由 _assert_front 负责。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), "click", quiet=False)
    # 不是 NOT_QUIET_CAPABLE（那是安静模式专属），而是旧的前台错误
    assert ei.value.code == ErrorCode.NOT_FRONT_WINDOW


# --------------------------------------------------------------------------
# 闸门顺序：安静模式判定必须在注入之前，且早于更细的几何校验
# --------------------------------------------------------------------------


def test_quiet_gate_runs_before_injection(env, monkeypatch):
    """拒绝时不能留下任何注入痕迹——这是「不打扰」的最低要求。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError):
        _run(_coord_target(), "click")
    assert env["coord"] == []


def test_quiet_gate_precedes_display_check(env, monkeypatch):
    """闸门在显示器校验之前：先告知「不会为你切台」，比「点不在屏幕上」更有用。

    两者都成立时，前者说明根因（不会切台），后者只是症状。
    """
    import computer_use.screens as screens

    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    monkeypatch.setattr(screens, "display_at",
                        lambda p, ds=None: (_ for _ in ()).throw(
                            ComputerUseError(ErrorCode.OUT_OF_BOUNDS, "不在任何显示器范围内")))
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), "click")
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE


def test_window_id_none_blocks_foreground_actions(env, monkeypatch):
    """没有 window_id 就无法证明目标已在前台 → 不能声称「安静」，必须拒。

    早期版本在这里放行，后果不是「保守与激进的选择」，而是一个真漏洞：
    type_text / key_press 不挑坐标，下游那句「坐标注入必须指定 window_id」兜不住它们，
    剪贴板内容会被直接粘贴进用户当前正在用的应用。
    """
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), "click", window_id=None)
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE
    assert env["coord"] == []


@pytest.mark.parametrize("action", ["type_text", "key_press"])
def test_keyboard_actions_without_window_id_are_blocked(env, monkeypatch, action):
    """键盘事件不需要坐标，所以「缺 window_id」不能靠坐标校验兜底。

    这两个动作会把剪贴板/按键送进**当前前台应用**，而那个应用可能是用户的编辑器、
    聊天窗口、支付页面。无法确认目标时必须拒。
    """
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), action, window_id=None, value="payload")
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE
    assert env["coord"] == [], "被拒的键盘动作绝不能已经注入出去"


def test_missing_window_id_error_tells_you_to_pass_it(env, monkeypatch):
    """提示必须是「补上 window_id」，而不是「切台」「改用 AX」那些不适用的出路。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_coord_target(), "type_text", window_id=None, value="x")
    hint = (ei.value.hint or "").lower()
    assert "window_id" in hint
    assert "quiet" in hint


def test_default_is_quiet():
    """默认值必须是「不打扰」——这是产品的默认姿态，不是可选项。"""
    import inspect

    sig = inspect.signature(Dispatcher.act)
    assert sig.parameters["quiet"].default is True
    sig = inspect.signature(Dispatcher.dispatch)
    assert sig.parameters["quiet"].default is True


# --------------------------------------------------------------------------
# activate 的退化后门
# --------------------------------------------------------------------------


def test_quiet_forbids_activate_from_falling_back_to_click(env, monkeypatch):
    """AXRaise 失败时 activate 会退化成点击——安静模式下必须切断这条路。

    否则「置焦」这个本该纯 IPC 的动作会静默注入鼠标事件，绕过所有闸门。
    """
    import computer_use.vision.coords as coords

    seen = {}

    def fake_execute(target, action, value, point, allow_click_fallback=True):
        seen["allow_click_fallback"] = allow_click_fallback
        return ActionResult(ok=True, element_id=target.element_id,
                            action=action, channel="vision")

    monkeypatch.setattr(coords, "execute", fake_execute)
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)

    _run(_coord_target(), "activate", quiet=True)
    assert seen["allow_click_fallback"] is False

    _run(_coord_target(), "activate", quiet=False)
    assert seen["allow_click_fallback"] is True


def test_activate_native_refuses_click_without_ax(monkeypatch):
    """没有 AX 引用 + 安静模式：直接报错，不能悄悄点一下。"""
    from computer_use.vision import coords as C

    clicked = []
    monkeypatch.setattr(C, "click", lambda p, **kw: clicked.append(p))

    t = Target(kind="coord", element_id="v1", role=Role.BUTTON, label="OK",
               bounds=Rect(100, 100, 40, 20), channel="vision", native=None)
    with pytest.raises(ComputerUseError) as ei:
        C.activate_native(t, allow_click=False)
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE
    assert clicked == []


def test_activate_native_clicks_when_allowed(monkeypatch):
    from computer_use.vision import coords as C

    clicked = []
    monkeypatch.setattr(C, "click", lambda p, **kw: clicked.append(p))

    t = Target(kind="coord", element_id="v1", role=Role.BUTTON, label="OK",
               bounds=Rect(100, 100, 40, 20), channel="vision", native=None)
    C.activate_native(t, allow_click=True)
    assert clicked == [Point(120, 110)]


class _FakeAS:
    """只回放预设返回码的 ApplicationServices 替身。

    AX 的失败以**返回值**形式给出（``-25206 ActionUnsupported`` /
    ``-25205 AttributeUnsupported``），pyobjc 不会抛异常。真机上正是这一点让
    ``activate_native`` 把被拒绝的置焦当成成功返回。
    """

    def __init__(self, raise_code: int, focus_code: int) -> None:
        self.raise_code = raise_code
        self.focus_code = focus_code
        self.focus_calls = 0

    def AXUIElementPerformAction(self, el, name):  # noqa: N802 - 与系统 API 同名
        return self.raise_code

    def AXUIElementSetAttributeValue(self, el, name, value):  # noqa: N802
        if name == "AXFocused":
            self.focus_calls += 1
            return self.focus_code
        return 0


def test_activate_refuses_when_ax_rejects_both_paths(monkeypatch):
    """AXRaise 与 AXFocused 都被明确拒绝时，安静模式必须如实报错。

    真机复现：文本编辑 AXHelpTag：AXRaise→-25206、AXFocused→-25205，
    两条路都没生效，改造前返回 ok=true / detail="AXRaise e3"。
    """
    from computer_use.vision import coords as C

    fake = _FakeAS(raise_code=-25206, focus_code=-25205)
    monkeypatch.setattr(C, "_AppServices", lambda: fake)
    clicked = []
    monkeypatch.setattr(C, "click", lambda p, **kw: clicked.append(p))

    t = Target(kind="coord", element_id="e3", role=Role.UNKNOWN, label="",
               bounds=Rect(100, 100, 40, 20), channel="vision", native=object())
    with pytest.raises(ComputerUseError) as ei:
        C.activate_native(t, allow_click=False)
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE
    assert fake.focus_calls == 1, "AXFocused 回退必须真的尝试过"
    assert clicked == [], "安静模式下不许退化成点击"


def test_activate_falls_back_to_focus_when_raise_rejected(monkeypatch):
    """AXRaise 被拒但 AXFocused 写入成功：这条回退必须仍然成立。"""
    from computer_use.vision import coords as C

    fake = _FakeAS(raise_code=-25206, focus_code=0)
    monkeypatch.setattr(C, "_AppServices", lambda: fake)
    monkeypatch.setattr(C, "click", lambda p, **kw: pytest.fail("不该点击"))

    t = Target(kind="coord", element_id="e1", role=Role.TEXT_AREA, label="",
               bounds=Rect(100, 100, 40, 20), channel="vision", native=object())
    C.activate_native(t, allow_click=False)  # 不抛异常即通过
    assert fake.focus_calls == 1


def test_activate_clicks_when_quiet_false_even_if_ax_rejects(monkeypatch):
    """quiet=false 时降级到点击是允许的，但必须真的点，不能报告成 AXRaise 成功。"""
    from computer_use.vision import coords as C

    fake = _FakeAS(raise_code=-25206, focus_code=-25205)
    monkeypatch.setattr(C, "_AppServices", lambda: fake)
    clicked = []
    monkeypatch.setattr(C, "click", lambda p, **kw: clicked.append(p))

    t = Target(kind="coord", element_id="e3", role=Role.UNKNOWN, label="",
               bounds=Rect(100, 100, 40, 20), channel="vision", native=object())
    C.activate_native(t, allow_click=True)
    assert clicked == [Point(120, 110)]


# --------------------------------------------------------------------------
# AX 失败后的降级：不许静默变成需要前台的动作
# --------------------------------------------------------------------------


@pytest.fixture
def ax_broken(monkeypatch):
    """AX 语义动作一律失败，坐标通道正常。用于测降级链路。"""
    import computer_use.ax.actions as ax_actions

    def failing_ax(target, action, value):
        return ActionResult(ok=False, element_id=target.element_id,
                            action=action, channel="ax", detail="AXPress 不支持")

    monkeypatch.setattr(ax_actions, "execute", failing_ax)


def test_ax_failure_does_not_silently_degrade_to_foreground_action(
        env, monkeypatch, ax_broken):
    """press 的 AX 失败后会用 click 顶上，而 click 要前台——安静模式下必须拦在降级处。

    不拦的后果：调用方以为发了个纯 IPC 的语义动作，实际发生的是一次鼠标注入。
    """
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_ax_target(), "press")
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE
    assert env["coord"] == [], "降级被拒时也不能留下注入痕迹"


def test_ax_failure_degrade_message_keeps_original_action_name(
        env, monkeypatch, ax_broken):
    """消息必须说「动作 press 失败」，不能说「动作 click 需要前台」——后者会让
    调用方怀疑自己误发了 click，排查方向完全跑偏。
    """
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_ax_target(), "press")
    msg = ei.value.message
    assert "press" in msg, f"必须保留原动作名，实际：{msg}"
    assert "click" in msg, "也要说明降级落点，否则调用方不知道被换成了什么"


def test_ax_failure_degrade_message_mentions_ax_failure(env, monkeypatch, ax_broken):
    """别让调用方以为是自己传错了 quiet：是 AX 实现不可用才走到降级的。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    with pytest.raises(ComputerUseError) as ei:
        _run(_ax_target(), "press")
    assert "AX" in ei.value.message


def test_ax_failure_to_non_foreground_fallback_is_allowed(env, monkeypatch, ax_broken):
    """focus → activate 是纯 IPC（AXRaise），降级本身不打扰用户，可以放行。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    res = _run(_ax_target(), "focus")
    assert res.ok and res.degraded is True
    assert env["coord"] == [("activate", Point(0, 0))]


def test_ax_failure_degrade_is_annotated_in_detail(env, monkeypatch, ax_broken):
    """放行的降级也必须在结果里说明，否则调用方以为 focus 的 AX 实现成功了。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)
    res = _run(_ax_target(), "focus")
    assert "focus" in res.detail
    assert "activate" in res.detail


def test_ax_failure_degrades_normally_when_quiet_false(env, monkeypatch, ax_broken):
    """显式 quiet=false 时降级照旧：调用方已经授权打扰。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: True)
    res = _run(_ax_target(), "press", quiet=False)
    assert res.ok and res.degraded is True
    assert env["coord"] == [("click", Point(140, 120))]


def test_ax_failure_on_already_front_window_is_allowed(env, monkeypatch, ax_broken):
    """目标本来就是前台：降级成 click 也不改变前台，quiet 不该拦。"""
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: True)
    res = _run(_ax_target(), "press")
    assert res.ok and res.degraded is True
    assert env["coord"] == [("click", Point(140, 120))]


def test_degrade_chain_failure_keeps_original_action_name(env, monkeypatch, ax_broken):
    """降级落点本身失败时，错误消息必须说明这是 focus 降级来的。

    真机复现：对 AX focus 被拒的元素发 focus，降级为 activate，而 activate 的
    AXRaise / AXFocused 也被拒（AXHelpTag：-25206 / -25205）。改造前消息是
    「元素 e3 无法通过 AXRaise/AXFocused 置前」——没提 focus，调用方会怀疑
    自己误发了 activate。
    """
    from computer_use.vision import coords as coords_mod

    seen = {}

    def failing_execute(target, action, value, point, allow_click_fallback=True):
        seen["action"] = action
        raise ComputerUseError(
            ErrorCode.NOT_QUIET_CAPABLE,
            "元素 e0 无法通过 AXRaise/AXFocused 置前，安静模式下不允许退化为鼠标点击",
        )

    monkeypatch.setattr(coords_mod, "execute", failing_execute)
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: False)

    with pytest.raises(ComputerUseError) as ei:
        _run(_ax_target(), "focus")
    assert seen["action"] == "activate", "降级落点应该是 activate"
    assert ei.value.code == ErrorCode.NOT_QUIET_CAPABLE, "原错误码不能被降级说明覆盖"
    assert "focus" in ei.value.message, f"必须保留原动作名，实际：{ei.value.message}"
    assert "activate" in ei.value.message, "也要说明降级落点"
