"""``type_text`` 的键盘落点校验（Windows / UIA）。

``type_text`` 注入的是全局 Unicode 事件流，落点是**当前焦点控件**而不是调用方
传的 ``element_id``。所以「窗口在前台」不等于「文本会写进那个输入框」：同窗口里
还有第二个输入框、焦点停在按钮上、焦点根本在别的应用，这三种情况下明文都会打进
错误的地方，且不会有任何报错。

这套用例锁的是判据表与「拒绝时绝不注入」这两件事。它不验证真机 UIA 行为——
那只能在 Windows 上跑；这里把 ``focus_state`` 换成可控字典，纯离线断言决策。
"""

from __future__ import annotations

import pytest

from computer_use import dispatcher as disp_mod
from computer_use import platform as plat_mod
from computer_use.dispatcher import Dispatcher
from computer_use.types import (
    ComputerUseError,
    ErrorCode,
    Rect,
    Role,
    Target,
    WindowInfo,
)
from computer_use.uia import win as uia_win
from computer_use.vision import coords

WIN = WindowInfo(window_id=4321, pid=88, app="notepad", title="t", bounds=Rect(0, 0, 800, 600))


@pytest.fixture
def on_windows(monkeypatch):
    """把平台裁决切成 Windows，并让 UIA 通道「可用」。"""
    monkeypatch.setattr(plat_mod, "WINDOWS", True, raising=False)
    monkeypatch.setattr(plat_mod, "MACOS", False, raising=False)
    monkeypatch.setattr(plat_mod, "can_uia", lambda: True)
    monkeypatch.setattr(coords, "_PLATFORM_OVERRIDE", "win", raising=False)
    return monkeypatch


def _focus(**over) -> dict:
    """一份「焦点正好落在目标输入框上」的基线，用例按需覆盖字段。"""
    data = {
        "ok": True,
        "has_focus": True,
        "in_window": True,
        "is_edit": True,
        "is_readonly": False,
        "is_password": False,
        "editable_count": 1,
        "automation_id": "txtName",
        "name": "姓名",
        "control_type": "ControlType.Edit",
    }
    data.update(over)
    return data


def _patch_focus(monkeypatch, data: dict) -> None:
    """替换 ``focus_state``：绝不真的起 PowerShell 桥接进程。"""
    monkeypatch.setattr(uia_win, "focus_state", lambda wid, timeout=1.0: data)


# ---------------------------------------------------------------------------
# 判据表：assert_typing_target 的放行 / 拒绝
# ---------------------------------------------------------------------------


def test_focus_on_target_element_is_allowed(on_windows):
    _patch_focus(on_windows, _focus())
    note = uia_win.assert_typing_target(4321, "txtName")
    assert "txtName" in note


def test_focus_on_another_element_is_blocked(on_windows):
    """调用方以为在写 A、实际焦点在 B：盲打会把明文送进另一个输入框。"""
    _patch_focus(on_windows, _focus(automation_id="txtEmail", name="邮箱"))
    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321, "txtName")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    assert "txtEmail" in ei.value.message and "txtName" in ei.value.message
    # 提示必须指向真正可行的替代路径
    assert "set_value" in (ei.value.hint or "")


def test_focus_outside_window_is_blocked(on_windows):
    _patch_focus(on_windows, _focus(in_window=False, automation_id="SearchBox"))
    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321, "SearchBox")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    assert "其他应用" in ei.value.message


def test_focus_on_non_editable_control_is_blocked(on_windows):
    """焦点停在按钮上时，按键会被当成快捷键而不是文本。"""
    _patch_focus(
        on_windows,
        _focus(automation_id="btnOk", name="确定", is_edit=False,
               control_type="ControlType.Button"),
    )
    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321, "btnOk")
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED
    assert "Button" in ei.value.message


def test_readonly_focus_is_blocked(on_windows):
    _patch_focus(on_windows, _focus(is_readonly=True))
    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321, "txtName")
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED
    assert "只读" in ei.value.message


def test_password_field_is_allowed(on_windows):
    """密码框只能靠键盘输入：ValuePattern 那条路已被上游刻意堵死。"""
    _patch_focus(on_windows, _focus(automation_id="txtPassword", is_password=True))
    note = uia_win.assert_typing_target(4321, "txtPassword")
    assert "密码" in note


def test_no_focus_info_with_single_editable_control_is_allowed(on_windows):
    """焦点查询不可用时，窗口内只有一个可编辑控件才不存在歧义。"""
    _patch_focus(on_windows, _focus(has_focus=False, automation_id="", name="",
                                   editable_count=1))
    note = uia_win.assert_typing_target(4321)
    assert "count=1" in note


def test_no_focus_info_with_multiple_editable_controls_is_unresolvable(on_windows):
    _patch_focus(on_windows, _focus(has_focus=False, automation_id="", name="",
                                   editable_count=2))
    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321)
    assert ei.value.code is ErrorCode.UNRESOLVABLE


def test_name_is_used_when_automation_id_is_absent(on_windows):
    """定位键回退顺序必须与 ``uia.actions`` 一致：AutomationId → Name。

    不一致时「控件没有 AutomationId」会让校验退化成「焦点在窗口内即可」，
    而两个同名输入框并存正是最该拦下的情形。
    """
    _patch_focus(on_windows, _focus(automation_id="", name="姓名"))
    assert "姓名" in uia_win.assert_typing_target(4321, None, "姓名")

    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321, None, "邮箱")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED


def test_focus_without_identity_does_not_pass_identified_target(on_windows):
    """目标带标识、焦点控件连标识都没有：不可能是同一个控件，不能放行。"""
    _patch_focus(on_windows, _focus(automation_id="", name=""))
    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321, "txtName")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED


def test_visual_target_only_checks_window_and_editability(on_windows):
    """视觉目标（v*）没有定位键：只校验「焦点在窗口内且可编辑」。"""
    _patch_focus(on_windows, _focus(automation_id="txtName"))
    assert uia_win.assert_typing_target(4321)  # 不比对具体控件

    _patch_focus(on_windows, _focus(in_window=False))
    with pytest.raises(ComputerUseError) as ei:
        uia_win.assert_typing_target(4321)
    assert ei.value.code is ErrorCode.RISKY_BLOCKED


# ---------------------------------------------------------------------------
# 分派层：拒绝必须发生在注入之前
# ---------------------------------------------------------------------------


def _uia_target(automation_id: str = "txtName", name: str = "姓名") -> Target:
    return Target(
        kind="ax",
        element_id="e1",
        role=Role.TEXT_FIELD,
        label=name,
        bounds=Rect(100, 100, 200, 30),
        channel="uia",
        native={"automation_id": automation_id, "name": name},
    )


@pytest.fixture
def env(on_windows):
    """把「注入」换成记录器：任何拒绝路径都必须是零调用。"""
    monkeypatch = on_windows
    calls: list[tuple] = []
    monkeypatch.setattr(disp_mod.win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: True)

    def fake_coord(target, action, value, point, **kw):
        calls.append((action, value, point))
        from computer_use.types import ActionResult

        return ActionResult(ok=True, element_id=target.element_id,
                            action=action, channel="vision")

    monkeypatch.setattr(coords, "execute", fake_coord)
    return calls


def _dispatch(target, action="type_text", value="张三", window_id=4321):
    return Dispatcher(lambda pid, wid, eid: target).dispatch(
        target, WIN.pid, window_id, action, value, False, False, True
    )


def test_type_text_blocked_before_injection_when_focus_elsewhere(env, on_windows):
    _patch_focus(on_windows, _focus(automation_id="txtEmail", name="邮箱"))
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_uia_target())
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    assert env == [], "被拒的动作绝不能已经注入出去"


def test_type_text_proceeds_when_focus_matches(env, on_windows):
    _patch_focus(on_windows, _focus())
    res = _dispatch(_uia_target())
    assert res.ok
    assert env and env[0][0] == "type_text"


def test_type_text_passes_name_for_controls_without_automation_id(env, on_windows):
    """落点校验必须跟着 UIA 的定位顺序走，否则无 AutomationId 的控件等于不校验。"""
    _patch_focus(on_windows, _focus(automation_id="", name="邮箱"))
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_uia_target(automation_id="", name="姓名"))
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    assert env == []


def test_type_text_requires_uia_channel(env, on_windows):
    """校验不了就等于不知道会写到哪里，而写入是单向的：宁可拒绝。"""
    on_windows.setattr(plat_mod, "can_uia", lambda: False)
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_uia_target())
    assert ei.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert "set_value" in (ei.value.hint or "")
    assert env == []


def test_key_press_is_not_affected(env, on_windows):
    """只给 type_text 加闸门：key_press 的落点由调用方显式指定的组合键决定。"""
    on_windows.setattr(uia_win, "focus_state", lambda *a, **kw: pytest.fail("不该查焦点"))
    res = _dispatch(_uia_target(), action="key_press", value="enter")
    assert res.ok


def test_no_window_id_skips_the_check(env, on_windows):
    """没有 window_id 时前面已有 NOT_QUIET_CAPABLE 兜底，这里不必重复报错。"""
    on_windows.setattr(uia_win, "focus_state", lambda *a, **kw: pytest.fail("不该查焦点"))
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_uia_target(), window_id=None)
    assert ei.value.code is ErrorCode.NOT_QUIET_CAPABLE
    assert env == []
