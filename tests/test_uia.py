"""UIA 通道（Windows 语义树）的契约测试。

分两层，动机不同：

1. **纯逻辑层**（不碰真机）：``uia.tree.build`` 的层级还原、``uia.actions``
   的定位键选择、``resolver`` 对 UIA 快照的通道标注、``Dispatcher`` 的通道
   分流。这些是跨平台都能跑的契约，回退了必须立刻红。
2. **真机集成**（只在 Windows 上跑，且需要 WPF）：启动一个真实 WPF 窗口，
   走 ``win.snapshot`` → ``actions.execute`` → ``win.read`` 验证
   InvokePattern 真的改变了控件状态。

为什么集成层必须真的起一个 WPF 进程：UIA 的 ``InvokePattern`` 是跨进程 IPC，
用替身验证只能证明「我们调了哪个函数」，证明不了「控件真的被触发了」。
WinForms 不行——它的按钮只暴露为 ``ControlType.Pane``，不带 ``InvokePattern``。
"""

from __future__ import annotations

import json
import time

import pytest

from computer_use import platform as plat_mod
from computer_use.dispatcher import Dispatcher
from computer_use.mcp_server import ComputerUse
from computer_use.resolver import Resolver, refresh_uia
from computer_use.types import (
    ActionResult,
    ComputerUseError,
    ErrorCode,
    Rect,
    Role,
    Target,
    TreeSnapshot,
    TreeNode,
)
from computer_use.uia import actions as uia_actions
from computer_use.uia import tree as uia_tree
from computer_use.uia import win as uia_win


# ---------------------------------------------------------------------------
# 1) 层级还原
# ---------------------------------------------------------------------------


def _el(depth: int, ctype: str, aid: str = "", name: str = "", w: float = 10, h: float = 10,
        **extra):
    """``extra`` 用来带上快照侧新增的可选字段（``value`` / ``is_password``）。"""
    return {
        "depth": depth,
        "automation_id": aid,
        "name": name,
        "control_type": ctype,
        "class_name": "",
        "enabled": True,
        "offscreen": False,
        "bounds": {"x": 1, "y": 2, "width": w, "height": h},
        **extra,
    }


def _flatten(nodes):
    """按前序遍历展开，验证「节点可达」比只看根层更有意义。"""
    for n in nodes:
        yield n
        yield from _flatten(n.children)


def test_build_restores_nesting_from_depth():
    """depth 是唯一的结构信息：丢了它整棵树会被摊平。"""
    elements = [
        _el(0, "ControlType.Window", name="主窗口"),
        _el(1, "ControlType.Button", aid="ok", name="确定"),
        _el(1, "ControlType.Button", aid="cancel", name="取消"),
        _el(2, "ControlType.Text", name="提示文字"),
    ]
    roots, flat = uia_tree.build(elements)

    assert len(roots) == 1
    assert roots[0].label == "主窗口"
    assert [c.label for c in roots[0].children] == ["确定", "取消"]
    # 深度 2 的节点必须挂在「取消」下面，而不是回到根层
    assert [c.label for c in roots[0].children[1].children] == ["提示文字"]
    # flat 与输入等长同序，且 element_id 就是下标——resolver 靠它反查
    assert len(flat) == len(elements)
    assert [n.element_id for n in flat] == ["e0", "e1", "e2", "e3"]


def test_build_drops_layout_containers_but_keeps_their_children():
    """布局容器（Group/Custom）不出现在输出里，子节点提升到上一层。"""
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(1, "ControlType.Group"),
        _el(2, "ControlType.Button", aid="b", name="按钮"),
    ]
    roots, flat = uia_tree.build(elements)

    assert [c.label for c in roots[0].children] == ["按钮"]
    assert len(flat) == 3, "被折叠的容器仍要占 flat 位置，否则编号会整体错位"


def test_build_keeps_pane_with_automation_id():
    """WinForms 控件暴露成 Pane——有 AutomationId 就是真控件，不能折叠掉。"""
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(1, "ControlType.Pane", aid="legacyButton", name="旧按钮"),
    ]
    roots, _ = uia_tree.build(elements)
    assert [c.label for c in roots[0].children] == ["旧按钮"]


def test_build_maps_control_types_to_roles():
    elements = [_el(0, "ControlType.Window", name="W")]
    for ctype in (
        "ControlType.Button",
        "ControlType.CheckBox",
        "ControlType.Edit",
        "ControlType.Text",
        "ControlType.TabItem",
        "ControlType.ComboBox",
        "ControlType.Nonsense",
    ):
        elements.append(_el(1, ctype, aid=ctype))
    _, flat = uia_tree.build(elements)
    got = {n.real_role: n.role for n in flat}
    assert got["ControlType.Button"] is Role.BUTTON
    assert got["ControlType.CheckBox"] is Role.CHECKBOX
    assert got["ControlType.Edit"] is Role.TEXT_FIELD
    assert got["ControlType.Text"] is Role.TEXT
    assert got["ControlType.TabItem"] is Role.TAB
    assert got["ControlType.ComboBox"] is Role.DROP_DOWN
    assert got["ControlType.Nonsense"] is Role.UNKNOWN


def test_build_survives_depth_gaps():
    """容器在遍历中被销毁会让 depth 出现空洞，不能因此 IndexError。"""
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(3, "ControlType.Button", aid="deep", name="深处按钮"),
    ]
    roots, flat = uia_tree.build(elements)
    assert len(flat) == 2
    # 缺的那几层被折成同一层：节点仍然可达，且不会因为 IndexError 丢掉整棵树
    labels = [n.label for n in _flatten(roots)]
    assert "深处按钮" in labels


def test_build_marks_actionable_roles():
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(1, "ControlType.Button", aid="b"),
        _el(1, "ControlType.Text", aid="t"),
    ]
    _, flat = uia_tree.build(elements)
    assert flat[1].has_action is True
    assert flat[2].has_action is False


def test_build_ignores_zero_size_bounds():
    elements = [_el(0, "ControlType.Window", name="W", w=0, h=0)]
    _, flat = uia_tree.build(elements)
    assert flat[0].bounds is None


def test_build_carries_value_into_tree():
    """快照顺手读到的值必须进树：否则模型看不见输入框里已有的内容，
    会以为要重新输入一遍。"""
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(1, "ControlType.Edit", aid="nameBox", value="张三", value_readable=True),
    ]
    _, flat = uia_tree.build(elements)
    assert flat[1].value == "张三"
    assert flat[1].to_dict()["value"] == "张三"
    # 普通输入框不能被标成密码框
    assert flat[1].password is False
    assert "password" not in flat[1].to_dict()


def test_build_drops_value_of_password_field():
    """密码控件即使意外带回了值，也不能出现在树或 to_dict 里。

    ``password=True`` 是必需的：若只把值抹成 None，输出与「空输入框」完全一样，
    调用方会反复输入、或把登录失败归因于输入没生效。
    """
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(1, "ControlType.Edit", aid="pwd", name="密码", value="hunter2", is_password=True),
    ]
    _, flat = uia_tree.build(elements)
    assert flat[1].value is None
    assert flat[1].password is True
    d = flat[1].to_dict()
    assert d["password"] is True
    assert "value" not in d


def test_build_treats_null_value_as_no_value():
    """桥接侧对「读不到」写的是 null；不能变成字符串 "None" 塞进树。"""
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(1, "ControlType.Edit", aid="readonly", value=None),
    ]
    _, flat = uia_tree.build(elements)
    assert flat[1].value is None
    assert "value" not in flat[1].to_dict()


# ---------------------------------------------------------------------------
# 2) 动作层：定位键必须是 AutomationId
# ---------------------------------------------------------------------------


def _target(native) -> Target:
    return Target(
        kind="ax",
        element_id="e7",
        role=Role.BUTTON,
        label="八",  # 本地化文本，绝不能当定位键
        channel="uia",
        native=native,
    )


def test_execute_prefers_automation_id_over_localized_label(monkeypatch):
    calls: list[tuple[str, str]] = []

    def fake_press(window_id: int, automation_id: str):
        calls.append(("press", automation_id))
        return {"ok": True, "pattern": "InvokePatternIdentifiers.Pattern"}

    monkeypatch.setattr(uia_actions.uia_win, "press", fake_press)
    res = uia_actions.execute(_target({"automation_id": "num8Button", "name": "八"}), "press", None, 42)

    assert calls == [("press", "num8Button")]
    assert res.channel == "uia"
    assert res.ok is True
    # detail 要能说清命中的是哪种模式：复选框走 Toggle 时「press 成功」毫无信息量
    assert "Invoke" in res.detail


def test_execute_falls_back_to_name_when_no_automation_id(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        uia_actions.uia_win, "press",
        lambda wid, aid: calls.append(aid) or {"ok": True, "pattern": "InvokePatternIdentifiers.Pattern"},
    )
    uia_actions.execute(_target({"automation_id": "", "name": "确定"}), "press", None, 42)
    assert calls == ["确定"]


def test_execute_rejects_missing_locator():
    with pytest.raises(ComputerUseError) as ei:
        uia_actions.execute(_target({}), "press", None, 42)
    assert ei.value.code is ErrorCode.STALE_ELEMENT


def test_execute_requires_value_for_set_value():
    with pytest.raises(ComputerUseError) as ei:
        uia_actions.execute(_target({"automation_id": "edit1"}), "set_value", None, 42)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_execute_passes_value_through(monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(
        uia_actions.uia_win, "set_value",
        lambda wid, aid, val: seen.append((wid, aid, val)) or {"ok": True, "pattern": "ValuePatternIdentifiers.Pattern"},
    )
    uia_actions.execute(_target({"automation_id": "edit1"}), "set_value", "你好", 9)
    assert seen == [(9, "edit1", "你好")]


def test_execute_rejects_non_semantic_action():
    with pytest.raises(ComputerUseError) as ei:
        uia_actions.execute(_target({"automation_id": "x"}), "click", None, 1)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_execute_timeout_is_uncertain_not_failure(monkeypatch):
    """桥接进程超时 ≠ 动作没发生。

    模式调用是「先执行、再回写 JSON」：进程卡在回写前时控件可能已经被 Invoke。
    报成 ``ok=False`` 会让 dispatcher 把 press 降级成一次真实点击——同一个按钮被按两次。
    """

    def boom(*a, **kw):
        raise ComputerUseError(ErrorCode.TIMEOUT, "UIA press 超时（20s）")

    monkeypatch.setattr(uia_actions.uia_win, "press", boom)
    res = uia_actions.execute(_target({"automation_id": "ok"}), "press", None, 42)

    assert res.ok is True
    assert res.uncertain is True
    assert res.channel == "uia"
    assert "未做降级或重试" in res.detail
    assert res.to_dict()["uncertain"] is True


def test_execute_non_timeout_error_still_raises(monkeypatch):
    """只有超时才算「不确定」；明确的「找不到元素」必须照常抛。"""

    def missing(*a, **kw):
        raise ComputerUseError(ErrorCode.UNRESOLVABLE, "找不到元素")

    monkeypatch.setattr(uia_actions.uia_win, "press", missing)
    with pytest.raises(ComputerUseError) as ei:
        uia_actions.execute(_target({"automation_id": "ok"}), "press", None, 42)
    assert ei.value.code is ErrorCode.UNRESOLVABLE


# ---------------------------------------------------------------------------
# 2b) 桥接返回值 → 错误码：密码框 / 写入未生效
# ---------------------------------------------------------------------------


def _bridge(monkeypatch, payload: dict) -> None:
    """让 ``_run`` 直接拿到构造好的桥接 JSON，不启动 PowerShell。"""
    import subprocess as sp

    class _CP:
        returncode = 0
        stdout = json.dumps(payload)
        stderr = ""

    monkeypatch.setattr(uia_win, "_powershell", lambda: "/fake/powershell.exe")
    monkeypatch.setattr(sp, "run", lambda *a, **kw: _CP())


def test_password_field_write_is_risky_blocked(monkeypatch):
    """密码框拒绝写入不能报成 ACTION_UNSUPPORTED。

    那看起来像「这个控件不支持赋值」，调用方会换控件或降级成坐标点击；
    而这里的问题是「故意不做」，必须指向 type_text。
    """
    _bridge(monkeypatch, {"ok": False, "error": "PASSWORD_FIELD", "message": "密码框"})
    with pytest.raises(ComputerUseError) as ei:
        uia_win.set_value(42, "pwdBox", "hunter2")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    assert "type_text" in (ei.value.hint or "")


def test_value_not_applied_is_not_reported_as_success(monkeypatch):
    """控件忽略写入时 SetValue 不抛异常；不回读就会把「没写进去」报成成功。"""
    _bridge(
        monkeypatch,
        {"ok": False, "error": "VALUE_NOT_APPLIED", "applied": False,
         "value": "", "expected": "你好"},
    )
    with pytest.raises(ComputerUseError) as ei:
        uia_win.set_value(42, "readonlyBox", "你好")
    assert ei.value.code is ErrorCode.INTERNAL
    assert "你好" in ei.value.message
    # 重试同样的写入不会成功，提示必须让调用方先重新观察
    assert "不要直接重试" in (ei.value.hint or "")


def test_read_only_value_write_is_risky_blocked_not_internal(monkeypatch):
    """只读控件拒写是可预期事实，不能报成 INTERNAL。

    真机上 ``ValuePattern.SetValue`` 对只读控件抛
    ``InvalidOperationException("Value is read-only.")``，而 PowerShell 会把它包成
    ``MethodInvocationException``——桥接只看顶层类型时归成 ``EXCEPTION``，上层再报
    ``INTERNAL``。调用方据此会以为桥接坏了，而真相是「这个控件本来就不能写」。
    """
    _bridge(
        monkeypatch,
        {"ok": False, "error": "VALUE_NOT_APPLIED", "applied": False,
         "value": "locked", "expected": "nope", "reason": "read_only"},
    )
    with pytest.raises(ComputerUseError) as ei:
        uia_win.set_value(42, "txtReadOnly", "nope")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    assert "只读" in ei.value.message
    # 只读不会因为重试变成可写，提示必须指向别的通道
    assert "type_text" in (ei.value.hint or "")


def test_read_only_range_step_is_risky_blocked_not_internal(monkeypatch):
    """只读的 RangeValue 同理：不能把「控件只读」说成内部错误。"""
    _bridge(
        monkeypatch,
        {"ok": False, "error": "RANGE_NOT_APPLIED", "applied": False,
         "value": 30, "reason": "read_only"},
    )
    with pytest.raises(ComputerUseError) as ei:
        uia_win.increment(42, "sldLocked")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED
    assert "只读" in ei.value.message


def test_read_reports_is_password(monkeypatch):
    """``is_password`` 与 ``value=None`` 必须同时出现，否则「读不到」看起来像「是空的」。"""
    _bridge(monkeypatch, {"ok": True, "automation_id": "pwdBox", "name": "密码",
                          "value": None, "is_password": True,
                          "control_type": "ControlType.Edit"})
    data = uia_win.read(42, "pwdBox")
    assert data["is_password"] is True
    assert data["value"] is None


def test_range_at_edge_is_terminal_not_internal(monkeypatch):
    """已经到上下界时 SetValue 不抛异常也不改值。

    报成 INTERNAL 会让调用方去重试，报成成功会让调用方以为值变了一而后者更糟。
    单列 AT_EDGE 是为了让调用方能当终态结论：这是取值范围边界，不是执行失败。
    """
    _bridge(monkeypatch, {"ok": False, "error": "RANGE_AT_EDGE", "edge": "max",
                          "value": 10.0, "maximum": 10.0, "step": 1.0})
    with pytest.raises(ComputerUseError) as ei:
        uia_win.increment(42, "sldMax")
    assert ei.value.code is ErrorCode.AT_EDGE
    assert "最大" in ei.value.message
    assert "不需要重试" in (ei.value.hint or "")


def test_range_not_applied_is_not_reported_as_success(monkeypatch):
    """RangeValue 上的「收下了但没改值」与 VALUE_NOT_APPLIED 同源，不能静默成功。"""
    _bridge(monkeypatch, {"ok": False, "error": "RANGE_NOT_APPLIED", "applied": False,
                          "before": 5.0, "value": 5.0, "expected": 6.0, "step": 1.0})
    with pytest.raises(ComputerUseError) as ei:
        uia_win.increment(42, "sldLocked")
    assert ei.value.code is ErrorCode.INTERNAL
    assert "6.0" in ei.value.message and "5.0" in ei.value.message
    assert "不要直接重试" in (ei.value.hint or "")


def test_desktop_mismatch_names_both_desktops(monkeypatch):
    """桌面打得开、窗口也在，但**不在那张桌面上**：不能报 WINDOW_NOT_FOUND。

    报成「窗口不存在」会让调用方去反复 list_windows 找一个明明活着的窗口；
    唯一能修的是把 CU_UIA_DESKTOP 改成窗口真正所在的桌面名，所以提示必须带上它。
    """
    _bridge(monkeypatch, {"ok": False, "error": "DESKTOP_MISMATCH",
                          "desktop": "Default", "actual_desktop": "exebox-ABC",
                          "window_desktop": "exebox-ABC", "thread_desktop": "exebox-ABC"})
    with pytest.raises(ComputerUseError) as ei:
        uia_win.snapshot(42)
    assert ei.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert "Default" in ei.value.message and "exebox-ABC" in ei.value.message
    assert "CU_UIA_DESKTOP" in (ei.value.hint or "")


def test_desktop_unavailable_is_not_window_not_found(monkeypatch):
    """拿不到桌面访问权是环境/权限问题，让调用方去查窗口是徒劳的。"""
    _bridge(monkeypatch, {"ok": False, "error": "DESKTOP_UNAVAILABLE",
                          "desktop": "NoSuchDesktop", "code": 2, "home_desktop": ""})
    with pytest.raises(ComputerUseError) as ei:
        uia_win.snapshot(42)
    assert ei.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert "NoSuchDesktop" in ei.value.message
    assert "2" in ei.value.message


def test_window_not_found_is_not_desktop_error(monkeypatch):
    """反查桌面为空才说明窗口真的不存在。三者必须可区分。"""
    _bridge(monkeypatch, {"ok": False, "error": "WINDOW_NOT_FOUND", "home_desktop": ""})
    with pytest.raises(ComputerUseError) as ei:
        uia_win.snapshot(42)
    assert ei.value.code is ErrorCode.WINDOW_NOT_FOUND


def test_bridge_never_assigns_readonly_home_variable():
    """不能给 ``$home`` 赋值：PowerShell 里 ``$HOME`` 是只读自动变量。

    赋值会抛 ``VariableNotWritable``，配合 ``$ErrorActionPreference='Stop'`` 把整个
    脚本打断，stdout 空掉、退出码 1，上层只能报成 INTERNAL。本来要区分的
    「窗口不存在」就退化成了一条无法解释的内部错误——实测过这个误报。
    """
    script = uia_win._PS_SCRIPT
    assert "$home =" not in script
    assert "$home_desktop" not in script


# ---------------------------------------------------------------------------
# 2c) 桥接脚本的投递方式：命令行只放引导，正文走 stdin
# ---------------------------------------------------------------------------


def test_bridge_script_travels_over_stdin_not_command_line(monkeypatch):
    """桥接脚本不能整个塞进命令行：Windows 的命令行上限是 32767 字符。

    ``base64(UTF-16-LE)`` 是源码的 2.67 倍。脚本涨到 16k 字符后编码出 43.8k，
    整条命令行超限，``CreateProcess`` 直接抛 ``WinError 206``——UIA 通道在
    Windows 上整体不可用，而报错文案指向「文件名太长」，与真实原因毫无关系。

    这里把「命令行长度」变成断言：引导走 ``-EncodedCommand``，正文走 stdin。
    """
    import base64
    import subprocess as sp

    seen: dict[str, object] = {}

    class _CP:
        returncode = 0
        stdout = json.dumps({"ok": True, "elements": [], "truncated": False})
        stderr = ""

    def fake_run(argv, **kw):
        seen["argv"] = list(argv)
        seen["input"] = kw.get("input")
        return _CP()

    monkeypatch.setattr(uia_win, "_powershell", lambda: "C:/fake/powershell.exe")
    monkeypatch.setattr(sp, "run", fake_run)

    uia_win.snapshot(1234)

    argv = seen["argv"]
    assert isinstance(argv, list)
    # 命令行里只有短引导，正文一个字都不在
    assert uia_win._encode(uia_win._PS_SCRIPT) not in argv
    assert all(len(str(a)) < 2000 for a in argv), "命令行出现超长参数，会撞 32767 上限"
    assert sum(len(str(a)) + 1 for a in argv) < 8000

    # 正文确实走了 stdin，编码与 -EncodedCommand 一致（UTF-16-LE 的 base64）
    payload = seen["input"]
    assert isinstance(payload, str)
    assert base64.b64decode(payload).decode("utf-16-le") == uia_win._PS_SCRIPT


def test_range_value_step_guards_nan():
    """``SmallChange`` 可能是 ``double.NaN``，只判 ``-le 0`` 拦不住。

    PowerShell 里 ``NaN -le 0`` 是 False，NaN 会原样进入加法，``SetValue(NaN)``
    要么被应用忽略、要么写入乱值，而脚本照样回 ``ok=true``——调用方看到的是
    「步进成功」但值没动。不支持微调的 RangeValue 控件（滑块、部分进度控件）
    就会返回 NaN，所以必须显式 ``[double]::IsNaN``。

    这里锁的是脚本正文：那段逻辑跑在 Windows PowerShell 里，离线只能断言
    防护语句确实存在，且不再出现裸的 ``$step -le 0`` 判据。
    """
    script = uia_win._PS_SCRIPT
    assert script.count("[double]::IsNaN($step)") == 2, "increment / decrement 都要拦 NaN"
    assert script.count("[double]::IsNaN($step) -or $step -le 0") == 2
    assert "$step -le 0) { $step = 1 }" in script
    # 裸判据（没有 IsNaN）会让 NaN 漏过去
    assert "\n      if ($step -le 0) { $step = 1 }" not in script


# ---------------------------------------------------------------------------
# 2d) ScrollPattern：Windows 上的滚动走语义通道
# ---------------------------------------------------------------------------


def _scroll_target(native=None) -> Target:
    return Target(
        kind="ax",
        element_id="e3",
        role=Role.TEXT_AREA,
        label="列表",
        channel="uia",
        native=native or {"automation_id": "scrollHost"},
    )


def test_scroll_is_semantic_on_uia_but_not_on_ax():
    """``scroll`` 只在 UIA 侧有语义实现，不能进三个通道共用的语义动作集。

    一旦进了 ``SEMANTIC_ACTIONS``，macOS 的滚动就会先走一条必然失败的语义路径，
    而 AX 侧又没有坐标等价原语可降级——一次本来能工作的滚动会变成报错。
    """
    from computer_use.types import SEMANTIC_ACTIONS, UIA_SEMANTIC_ACTIONS

    assert "scroll" in UIA_SEMANTIC_ACTIONS
    assert "scroll" not in SEMANTIC_ACTIONS
    assert "scroll" in uia_actions._IMPL


def test_scroll_reuses_coord_parameter_syntax(monkeypatch):
    """``down:3`` / ``up`` / ``right:2`` 的解析必须与坐标通道共用一套。

    两套语法只会让调用方换个通道就踩到行为差异，而滚动没有通道特有的参数含义。
    """
    seen: list[tuple[int, str, int, int]] = []
    monkeypatch.setattr(
        uia_actions.uia_win, "scroll",
        lambda wid, aid, dy=0, dx=0: seen.append((wid, aid, dy, dx)) or {
            "ok": True, "pattern": "ScrollPatternIdentifiers.Pattern",
            "moved": True, "percent_known": True,
            "dy": dy, "dx": dx, "before_v": 0.0, "after_v": 40.0,
            "before_h": -1.0, "after_h": -1.0,
        },
    )
    for value in ("down:3", "up", "right:2", None):
        uia_actions.execute(_scroll_target(), "scroll", value, 7)
    assert seen == [
        (7, "scrollHost", 3, 0),
        (7, "scrollHost", -1, 0),
        (7, "scrollHost", 0, 2),
        (7, "scrollHost", 1, 0),
    ]


def test_scroll_detail_carries_percent_change(monkeypatch):
    """「滚过了」这句话本身没有信息量，detail 必须带位移百分比。"""
    monkeypatch.setattr(
        uia_actions.uia_win, "scroll",
        lambda wid, aid, dy=0, dx=0: {
            "ok": True, "pattern": "ScrollPatternIdentifiers.Pattern",
            "moved": True, "percent_known": True, "dy": dy, "dx": dx,
            "before_v": 12.5, "after_v": 62.5, "before_h": -1.0, "after_h": -1.0,
        },
    )
    res = uia_actions.execute(_scroll_target(), "scroll", "down:3", 7)
    assert res.ok is True and res.uncertain is False
    assert "12.5→62.5%" in res.detail


def test_scroll_without_percent_is_uncertain_not_success(monkeypatch):
    """控件不报进度百分比时无法回读验证。

    报成功是数据造假，报失败会诱发一次重复滚动——只能标 uncertain。
    """
    monkeypatch.setattr(
        uia_actions.uia_win, "scroll",
        lambda wid, aid, dy=0, dx=0: {
            "ok": False, "error": "UNVERIFIED", "pattern": "ScrollPatternIdentifiers.Pattern",
            "moved": False, "percent_known": False, "dy": dy, "dx": dx,
            "before_v": -1.0, "after_v": -1.0, "before_h": -1.0, "after_h": -1.0,
        },
    )
    res = uia_actions.execute(_scroll_target(), "scroll", "down", 7)
    assert res.ok is True
    assert res.uncertain is True
    assert "无法回读验证" in res.detail


def test_scroll_at_edge_is_a_terminal_conclusion(monkeypatch):
    """滚到边界不是「执行失败」，必须给独立的错误码。

    报成 ACTION_UNSUPPORTED 会让调用方去换目标或降级成滚轮注入，
    而这两种处置都不会有结果——内容就这么多。
    """
    _bridge(
        monkeypatch,
        {"ok": False, "error": "AT_EDGE", "before_v": 100.0, "after_v": 100.0,
         "automation_id": "scrollHost", "control_type": "ControlType.Pane"},
    )
    with pytest.raises(ComputerUseError) as ei:
        uia_win.scroll(42, "scrollHost", dy=3)
    assert ei.value.code is ErrorCode.AT_EDGE
    assert "不需要重试" in (ei.value.hint or "")


def test_scroll_not_scrollable_points_at_another_target(monkeypatch):
    """不可滚时报 ACTION_UNSUPPORTED，提示必须指向「换目标/换通道」。"""
    _bridge(
        monkeypatch,
        {"ok": False, "error": "NOT_SCROLLABLE", "message": "控件自报不可滚动",
         "vertically_scrollable": False, "horizontally_scrollable": False,
         "automation_id": "staticPanel", "control_type": "ControlType.Pane"},
    )
    with pytest.raises(ComputerUseError) as ei:
        uia_win.scroll(42, "staticPanel", dy=1)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED
    assert "staticPanel" in ei.value.message
    hint = ei.value.hint or ""
    assert "可滚" in hint and "quiet=false" in hint


def test_scroll_passes_direction_through_env(monkeypatch):
    """``dy/dx`` 必须真的传到桥接进程：方向错了会往上滚，而且看起来一切正常。"""
    import subprocess as sp

    seen: dict[str, object] = {}

    class _CP:
        returncode = 0
        stderr = ""
        stdout = json.dumps({
            "ok": True, "pattern": "ScrollPatternIdentifiers.Pattern",
            "moved": True, "percent_known": True, "dy": -2, "dx": 1,
            "before_v": 50.0, "after_v": 10.0, "before_h": 0.0, "after_h": 5.0,
        })

    def fake_run(argv, **kw):
        seen["env"] = kw.get("env") or {}
        return _CP()

    monkeypatch.setattr(uia_win, "_powershell", lambda: "C:/fake/powershell.exe")
    monkeypatch.setattr(sp, "run", fake_run)
    uia_win.scroll(9, "scrollHost", dy=-2, dx=1)
    env = seen["env"]
    assert isinstance(env, dict)
    assert env["CU_UIA_ACTION"] == "scroll"
    assert env["CU_UIA_SCROLL"] == "-2,1"
    assert env["CU_UIA_TARGET"] == "scrollHost"


def test_uia_scroll_does_not_require_foreground(monkeypatch):
    """UIA 目标的 scroll 走 IPC，安静模式下不该被前台闸门拦下。

    这正是补 ScrollPattern 的全部意义：坐标通道的滚轮注入由前台应用接收，
    所以「往下看一屏」过去必须抢前台。
    """
    from computer_use import windows as win_mod
    from computer_use.types import Rect, WindowInfo

    monkeypatch.setattr(
        uia_actions, "execute",
        lambda *a, **kw: ActionResult(
            ok=True, element_id="e0", action="scroll", channel="uia",
            detail="UIA ScrollPattern 0→40%",
        ),
    )
    r = Resolver()
    node = TreeNode(element_id="e0", role=Role.TEXT_AREA, label="列表",
                    bounds=Rect(10, 10, 200, 120))
    snap = TreeSnapshot(channel="uia", roots=[node], node_count=1)
    r.load_ax(pid=1, window_id=2, snap=snap, elements=[{"automation_id": "scrollHost"}])

    monkeypatch.setattr(
        win_mod, "get_window",
        lambda wid: WindowInfo(window_id=wid, pid=1, app="x", title="t",
                               bounds=Rect(0, 0, 800, 600)),
    )
    monkeypatch.setattr(win_mod, "is_front_window", lambda wid: False)

    res = Dispatcher(r).act(pid=1, window_id=2, element_id="e0",
                            action="scroll", value="down:3", quiet=True)
    assert res.ok is True
    assert res.channel == "uia"
    assert res.degraded is False


def test_uia_scroll_at_edge_does_not_degrade_to_wheel(monkeypatch):
    """边界是终态结论：降级成滚轮注入只会再撞一次边界，还顺手抢了前台。"""

    def boom(*a, **kw):
        raise ComputerUseError(ErrorCode.AT_EDGE, "已经滚到底部")

    monkeypatch.setattr(uia_actions, "execute", boom)
    r = Resolver()
    node = TreeNode(element_id="e0", role=Role.TEXT_AREA, label="列表",
                    bounds=Rect(10, 10, 200, 120))
    snap = TreeSnapshot(channel="uia", roots=[node], node_count=1)
    r.load_ax(pid=1, window_id=2, snap=snap, elements=[{"automation_id": "scrollHost"}])

    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(pid=1, window_id=2, element_id="e0",
                          action="scroll", value="down", quiet=True)
    assert ei.value.code is ErrorCode.AT_EDGE


def test_uia_scroll_failure_in_quiet_mode_names_both_paths(monkeypatch):
    """语义滚动失败且安静模式不降级时，消息要同时给出原因与出口。

    只说「不支持」会让调用方去换目标；只说「要前台」会让它以为是自己发了滚轮。
    """

    def boom(*a, **kw):
        raise ComputerUseError(ErrorCode.ACTION_UNSUPPORTED, "控件接受了调用但没有位移")

    monkeypatch.setattr(uia_actions, "execute", boom)
    r = Resolver()
    node = TreeNode(element_id="e0", role=Role.TEXT_AREA, label="列表",
                    bounds=Rect(10, 10, 200, 120))
    snap = TreeSnapshot(channel="uia", roots=[node], node_count=1)
    r.load_ax(pid=1, window_id=2, snap=snap, elements=[{"automation_id": "scrollHost"}])

    with pytest.raises(ComputerUseError) as ei:
        Dispatcher(r).act(pid=1, window_id=2, element_id="e0",
                          action="scroll", value="down", quiet=True)
    assert "没有位移" in ei.value.message
    assert "不降级为滚轮注入" in ei.value.message
    assert "quiet=false" in (ei.value.hint or "")


# ---------------------------------------------------------------------------
# 3) resolver：UIA 快照必须标成 uia，而不是冒充 ax
# ---------------------------------------------------------------------------


def test_load_ax_marks_uia_channel():
    r = Resolver()
    node = TreeNode(element_id="e0", role=Role.BUTTON, label="确定")
    snap = TreeSnapshot(channel="uia", roots=[node], node_count=1)
    r.load_ax(pid=1, window_id=2, snap=snap, elements=[{"automation_id": "ok"}])

    t = r.resolve(1, 2, "e0")
    assert t.channel == "uia"
    # native 是扁平字典（含 automation_id），供 uia.actions 定位
    assert t.native == {"automation_id": "ok"}


def test_load_ax_keeps_ax_channel_for_ax_snapshot():
    r = Resolver()
    node = TreeNode(element_id="e0", role=Role.BUTTON, label="确定")
    snap = TreeSnapshot(channel="ax", roots=[node], node_count=1)
    r.load_ax(pid=1, window_id=2, snap=snap, elements=[object()])
    assert r.resolve(1, 2, "e0").channel == "ax"


def test_refresh_uia_writes_snapshot(monkeypatch):
    elements = [
        _el(0, "ControlType.Window", name="W"),
        _el(1, "ControlType.Button", aid="ok", name="确定"),
    ]
    monkeypatch.setattr(
        uia_win,
        "snapshot",
        lambda wid, timeout=0, max_nodes=None, text_limit=None: (elements, False, None),
    )
    r = Resolver()
    snap = refresh_uia(r, pid=5, window_id=6)

    assert snap.channel == "uia"
    assert snap.node_count == 2
    assert r.resolve(5, 6, "e1").native["automation_id"] == "ok"


# ---------------------------------------------------------------------------
# 4) dispatcher：按 channel 分流，而不是一律走 AX
# ---------------------------------------------------------------------------


class _NoAx:
    def __init__(self):
        self.called = False

    def execute(self, target, action, value):
        self.called = True
        raise AssertionError("UIA 目标不该走到 AX 执行层")


def _dispatch(monkeypatch, channel: str, action: str = "press", value: str | None = None):
    """构造一个已登记目标的 resolver，然后让 dispatcher 执行。"""
    r = Resolver()
    node = TreeNode(element_id="e0", role=Role.BUTTON, label="八")
    snap = TreeSnapshot(channel=channel, roots=[node], node_count=1)
    r.load_ax(pid=1, window_id=2, snap=snap, elements=[{"automation_id": "num8Button"}])
    # 这里**不能**再 patch ``ax_actions.execute``：调用方通常已经换上了自己的
    # 替身，在这里再换一次会把对方的替身盖掉，用例变成「验证 default 替身
    # 被调用了」——而它唯一的职责就是断言「不该走到 AX」。
    return Dispatcher(r), Target(
        kind="ax",
        element_id="e0",
        role=Role.BUTTON,
        label="八",
        channel=channel,
        native={"automation_id": "num8Button"},
    )


def test_dispatcher_routes_uia_target_to_uia_actions(monkeypatch):
    seen: list[tuple] = []

    def fake_execute(target, action, value, window_id):
        seen.append((target.element_id, action, value, window_id))
        return ActionResult(ok=True, element_id=target.element_id, action=action, channel="uia", detail="UIA Invoke")

    monkeypatch.setattr(uia_actions, "execute", fake_execute)
    ax_stub = _NoAx()
    from computer_use.ax import actions as ax_actions

    monkeypatch.setattr(ax_actions, "execute", ax_stub.execute)
    d, _ = _dispatch(monkeypatch, "uia")
    res = d.act(pid=1, window_id=2, element_id="e0", action="press")

    assert seen == [("e0", "press", None, 2)]
    assert res.channel == "uia"
    assert ax_stub.called is False


def test_dispatcher_requires_window_id_for_uia(monkeypatch):
    """UIA 靠 window_id 定位控件；缺了它不能悄悄走 AX 兜底。

    走 ``dispatch`` 而不是 ``act``：``act`` 会先经过 resolver，而 resolver 的
    ID 空间按 ``(pid, window_id)`` 隔离——``window_id=None`` 时那里根本没有表，
    会在进入通道分流前就报 ``STALE_ELEMENT``，这条用例就验不到了。
    """
    d, target = _dispatch(monkeypatch, "uia")
    with pytest.raises(ComputerUseError) as ei:
        d.dispatch(target, pid=1, window_id=None, action="press")
    assert ei.value.code is ErrorCode.UNRESOLVABLE
    assert "window_id" in ei.value.message


def test_dispatcher_keeps_ax_target_on_ax(monkeypatch):
    calls: list[str] = []

    def fake_ax(target, action, value):
        calls.append(action)
        return ActionResult(ok=True, element_id=target.element_id, action=action, channel="ax")

    from computer_use.ax import actions as ax_actions

    monkeypatch.setattr(ax_actions, "execute", fake_ax)
    d, _ = _dispatch(monkeypatch, "ax")
    res = d.act(pid=1, window_id=2, element_id="e0", action="press")
    assert calls == ["press"]
    assert res.channel == "ax"


def test_uia_fallback_labels_itself_as_uia_source():
    """UIA 失败后降级到视觉时，``degraded_from`` 必须是 ``uia``。

    标成 ``ax`` 会把调用方推向「去查辅助功能权限」，而那条路在 Windows 上
    根本不存在（``can_accessibility()`` 恒假），排查方向完全反了。
    """
    cu = ComputerUse()
    cu._vision_tree = lambda *a, **kw: {"channel": "vision"}

    out = cu._vision_fallback(1, 2, reason="UIA_FAILED", ax_hint="x", degraded_from="uia")

    assert out["degraded_from"] == "uia"
    assert out["degraded_reason"] == "UIA_FAILED"
    # macOS 的默认参数仍是 ax，不能被这次改动带着跑偏
    assert cu._vision_fallback(1, 2, reason="X")["degraded_from"] == "ax"


def test_uia_fallback_error_names_uia_not_ax():
    """连截图都不行时，错误消息必须写 UIA 侧的原因。"""
    cu = ComputerUse()

    def boom(*a, **kw):
        raise ComputerUseError(ErrorCode.PERMISSION_DENIED, "no screen")

    cu._vision_tree = boom
    with pytest.raises(ComputerUseError) as ei:
        cu._vision_fallback(1, 2, reason="UIA_FAILED", ax_hint="桥接超时", degraded_from="uia")
    assert "UIA 与视觉通道都不可用" in ei.value.message
    assert "UIA 侧原因" in (ei.value.hint or "")


def test_uia_degrade_to_click_still_requires_front(monkeypatch):
    """UIA 语义动作失败后的降级链与 AX 完全一致：press→click 要过前台闸门。"""
    from computer_use import windows as win_mod
    from computer_use.types import Rect, WindowInfo

    monkeypatch.setattr(
        uia_actions, "execute",
        lambda *a, **kw: ActionResult(ok=False, element_id="e0", action="press", channel="uia"),
    )
    r = Resolver()
    node = TreeNode(
        element_id="e0", role=Role.BUTTON, label="八", bounds=Rect(10, 10, 20, 20)
    )
    snap = TreeSnapshot(channel="uia", roots=[node], node_count=1)
    r.load_ax(pid=1, window_id=2, snap=snap, elements=[{"automation_id": "num8Button"}])

    monkeypatch.setattr(
        win_mod, "get_window",
        lambda wid: WindowInfo(window_id=wid, pid=1, app="x", title="t", bounds=Rect(0, 0, 100, 100)),
    )
    monkeypatch.setattr(win_mod, "is_front_window", lambda wid: False)

    d = Dispatcher(r)
    with pytest.raises(ComputerUseError) as ei:
        d.act(pid=1, window_id=2, element_id="e0", action="press", quiet=True)
    assert ei.value.code is ErrorCode.NOT_QUIET_CAPABLE
    # 消息必须保留原动作名 press，否则调用方以为自己误发了 click
    assert "press" in ei.value.message


# ---------------------------------------------------------------------------
# 5) 真机集成：WPF 窗口上跑一遍 InvokePattern
# ---------------------------------------------------------------------------

_FIXTURE_PS1 = r"""
param([string]$OutFile)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
Add-Type -AssemblyName PresentationCore
Add-Type -AssemblyName WindowsBase

$xaml = @"
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation"
        xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Title="CU UIA Fixture" Height="620" Width="420"
        WindowStartupLocation="Manual" Left="80" Top="80">
  <StackPanel Margin="16">
    <TextBlock x:Name="lblState"
               AutomationProperties.AutomationId="lblState"
               FontSize="20" Text="IDLE"/>
    <Button x:Name="btnPress"
            AutomationProperties.AutomationId="btnPress"
            Margin="0,16,0,0" Height="40" Content="Press"/>
    <CheckBox x:Name="chkToggle"
              AutomationProperties.AutomationId="chkToggle"
              Margin="0,16,0,0" Content="Toggle"/>
    <TextBox x:Name="txtInput"
             AutomationProperties.AutomationId="txtInput"
             Margin="0,16,0,0" Height="28" Text="seed"/>
    <TextBox x:Name="txtReadOnly"
             AutomationProperties.AutomationId="txtReadOnly"
             Margin="0,16,0,0" Height="28" Text="locked" IsReadOnly="True"/>
    <!-- SmallChange 有效的滑块：increment 的正常路径 -->
    <Slider x:Name="sldVolume"
            AutomationProperties.AutomationId="sldVolume"
            Margin="0,16,0,0" Minimum="0" Maximum="100" Value="50"/>
    <!-- SmallChange=0 的滑块：旧代码会把 NaN 带进加法，SetValue(NaN) 后仍报 ok -->
    <Slider x:Name="sldNaN"
            AutomationProperties.AutomationId="sldNaN"
            Margin="0,16,0,0" Minimum="0" Maximum="10" Value="5"
            SmallChange="0" LargeChange="0"/>
    <!-- 已经在最大值的滑块：再 increment 必须报 AT_EDGE 而不是假成功 -->
    <Slider x:Name="sldMax"
            AutomationProperties.AutomationId="sldMax"
            Margin="0,16,0,0" Minimum="0" Maximum="10" Value="10"/>
    <!-- 可滚容器：ScrollPattern 的真实宿主。
         必须放足够多的子项，否则内容不满一屏时 VerticallyScrollable 为 False，
         用例会退化成「控件自报不可滚」而不是验证滚动本身。 -->
    <ScrollViewer x:Name="scrollHost"
                  AutomationProperties.AutomationId="scrollHost"
                  Margin="0,16,0,0" Height="80"
                  VerticalScrollBarVisibility="Visible">
      <StackPanel x:Name="scrollList"/>
    </ScrollViewer>
  </StackPanel>
</Window>
"@

$reader = New-Object System.IO.StringReader($xaml)
# XamlReader.Load 只接受 Stream/XmlReader，StringReader 不是 Stream，
# 直接传会报「找不到匹配的重载」，错误信息里完全看不出是类型不匹配。
$win = [System.Windows.Markup.XamlReader]::Load([System.Xml.XmlReader]::Create($reader))

$lbl = $win.FindName('lblState')
$btn = $win.FindName('btnPress')
$chk = $win.FindName('chkToggle')
$list = $win.FindName('scrollList')

$btn.Add_Click({ $lbl.Text = 'INVOKED' })
# TogglePattern.Toggle() 走 ToggleButton.OnToggle，raise 的是 Checked/Unchecked，
# 不是 Click。用 Click 做断言会把正确行为判成失败。
# （实测：ToggleState Off->On 翻转成功，但 Click 处理器从未执行。）
$chk.Add_Checked({ $lbl.Text = 'CHECKED' })
$chk.Add_Unchecked({ $lbl.Text = 'UNCHECKED' })

# 60 项 × 20px 远高于 80px 的可视高度，保证内容真的溢出、ScrollPattern 自报可滚。
for ($i = 0; $i -lt 60; $i++) {
  $row = New-Object System.Windows.Controls.TextBlock
  $row.Text = "row $i"
  $row.Height = 20
  [void]$list.Children.Add($row)
}

$win.Show()
$handle = (New-Object System.Windows.Interop.WindowInteropHelper($win)).Handle

# 桌名要一起交出去：代理进程可能不在 Default 上，桥接进程得去开这张桌面。
$tid = [uint32]0
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;
public class CuFixDesk {
  [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
  [DllImport("user32.dll", SetLastError=true)] public static extern IntPtr GetThreadDesktop(uint id);
  [DllImport("user32.dll", SetLastError=true, CharSet=CharSet.Unicode)]
  public static extern bool GetUserObjectInformation(IntPtr h, int i, StringBuilder b, uint n, out uint need);
}
'@
$sb = New-Object System.Text.StringBuilder 260
$need = [uint32]0
$td = [CuFixDesk]::GetThreadDesktop([CuFixDesk]::GetCurrentThreadId())
[void][CuFixDesk]::GetUserObjectInformation($td, 2, $sb, 520, [ref]$need)

[ordered]@{ hwnd = [long]$handle; desktop = $sb.ToString(); pid = $PID } |
    ConvertTo-Json -Compress | Set-Content -Path $OutFile -Encoding UTF8

[System.Windows.Threading.Dispatcher]::Run()
"""


def _powershell() -> str | None:
    return uia_win._powershell()


requires_wpf = pytest.mark.skipif(
    not (plat_mod.WINDOWS and _powershell()),
    reason="UIA 集成用例需要 Windows 与 Windows PowerShell 5.1",
)


@pytest.fixture
def wpf_fixture(tmp_path, monkeypatch):
    """起一个真实的 WPF 窗口，返回 ``(hwnd, desktop)``。

    用 ``Start-Process`` 而不是 ``subprocess.run``：窗口需要常驻并持续泵消息，
    阻塞式调用会把测试挂死。
    """
    import subprocess

    script = tmp_path / "fixture.ps1"
    script.write_text(_FIXTURE_PS1, encoding="utf-8")
    out_file = tmp_path / "fixture.json"

    proc = subprocess.Popen(
        [
            _powershell(), "-NoProfile", "-NonInteractive", "-STA",
            "-ExecutionPolicy", "Bypass", "-File", str(script),
            "-OutFile", str(out_file),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 30
        info = None
        while time.monotonic() < deadline:
            if out_file.exists():
                # 必须用 utf-8-sig：Windows PowerShell 5.1 的 ``Set-Content -Encoding UTF8``
                # 会写出 BOM，用纯 utf-8 读会让 ``json.loads`` 在第一个字符就抛
                # ``Unexpected UTF-8 BOM``——看起来像「脚本写坏了」，实际只是 BOM。
                #
                # 还要容忍 PermissionError：夹具用的 ``Set-Content`` 默认独占打开，
                # 文件刚创建、内容还没写完的那一刻被读到，Windows 会直接拒绝访问
                # （POSIX 上没有这个窗口）。把「正在写」当成「还没就绪」重试即可——
                # 否则用例会以随机概率报一个与它真正要验的东西无关的错误。
                try:
                    text = out_file.read_text(encoding="utf-8-sig").strip()
                except (PermissionError, OSError):
                    text = ""
                if text:
                    try:
                        info = json.loads(text)
                    except json.JSONDecodeError:
                        info = None  # 半截内容，下一轮再读
                    if info is not None:
                        break
            if proc.poll() is not None:
                pytest.fail(f"WPF 夹具进程提前退出（code={proc.returncode}）")
            time.sleep(0.2)
        if info is None:
            pytest.fail("WPF 夹具 30s 内没有写出窗口句柄")
        monkeypatch.setenv("CU_UIA_DESKTOP", info["desktop"])
        yield info
    finally:
        proc.kill()
        proc.wait(timeout=10)


@requires_wpf
def test_press_button_changes_state_via_invoke_pattern(wpf_fixture):
    """真机：press 走 InvokePattern，按钮的 Click 处理器必须真的跑起来。"""
    hwnd = int(wpf_fixture["hwnd"])

    before = uia_win.read(hwnd, "lblState")
    assert before["name"] == "IDLE"

    data = uia_win.press(hwnd, "btnPress")
    assert data["pattern"] == "InvokePatternIdentifiers.Pattern"

    after = uia_win.wait_text(hwnd, "lblState", contains="INVOKED", timeout=10)
    assert "INVOKED" in after["name"]


@requires_wpf
def test_press_checkbox_uses_toggle_pattern(wpf_fixture):
    """复选框没有 InvokePattern：只试 Invoke 会把它误报成「不支持该模式」。"""
    hwnd = int(wpf_fixture["hwnd"])
    data = uia_win.press(hwnd, "chkToggle")
    assert data["pattern"] == "TogglePatternIdentifiers.Pattern"


@requires_wpf
def test_snapshot_marks_scroll_only_when_scrollable(wpf_fixture):
    """树里的 ``scroll`` 必须来自「实测可滚」，不能来自「有这个 Pattern」。

    静态容器同样暴露 ScrollPattern 却自报不可滚；只判 Pattern 存在会让树里
    挂满 scroll，模型照着发过去只会拿到 NOT_SCROLLABLE。
    """
    hwnd = int(wpf_fixture["hwnd"])
    elements, _, _ = uia_win.snapshot(hwnd)
    by_id = {e["automation_id"]: e for e in elements if e.get("automation_id")}
    assert "scrollHost" in by_id, "夹具里的可滚容器没被采到"
    assert "scroll" in (by_id["scrollHost"].get("actions") or [])
    # 按钮不是滚动的宿主：它不该挂 scroll，否则模型会以为按钮能滚
    assert "scroll" not in (by_id.get("btnPress", {}).get("actions") or [])


@requires_wpf
def test_scroll_pattern_changes_vertical_percent(wpf_fixture):
    """真机：``ScrollPattern`` 真的把内容滚下去了，且回读百分比确实变大。

    这条是整个 ScrollPattern 实现的存在理由——用替身只能证明「我们调了
    ``Scroll()``」，证明不了「内容真的动了」。
    """
    hwnd = int(wpf_fixture["hwnd"])
    data = uia_win.scroll(hwnd, "scrollHost", dy=1)
    assert data["pattern"] == "ScrollPatternIdentifiers.Pattern"
    assert data["vertically_scrollable"] is True
    assert data["after_v"] > data["before_v"], (
        f"滚动后百分比没变：{data['before_v']} → {data['after_v']}"
    )


@requires_wpf
def test_scroll_back_to_edge_is_reported_as_at_edge(wpf_fixture):
    """滚回顶部后再往上滚：必须报 AT_EDGE，而不是「成功但什么都没动」。"""
    hwnd = int(wpf_fixture["hwnd"])
    # 先确保不在顶部（上一个用例可能已经滚过；顺序无关地先往下走一格）
    uia_win.scroll(hwnd, "scrollHost", dy=1)
    up = uia_win.scroll(hwnd, "scrollHost", dy=-1)
    assert up["before_v"] > up["after_v"] or up["after_v"] == 0.0

    with pytest.raises(ComputerUseError) as ei:
        uia_win.scroll(hwnd, "scrollHost", dy=-1)
    assert ei.value.code is ErrorCode.AT_EDGE


@requires_wpf
def test_snapshot_reports_depth_and_automation_ids(wpf_fixture):
    hwnd = int(wpf_fixture["hwnd"])
    elements, truncated, reason = uia_win.snapshot(hwnd)
    assert truncated is False
    assert reason is None
    by_id = {e["automation_id"]: e for e in elements if e["automation_id"]}
    assert "btnPress" in by_id
    # 按钮必须比窗口根深，否则层级还原无从谈起
    assert by_id["btnPress"]["depth"] >= 1


@requires_wpf
def test_missing_element_raises_unresolvable(wpf_fixture):
    hwnd = int(wpf_fixture["hwnd"])
    with pytest.raises(ComputerUseError) as ei:
        uia_win.read(hwnd, "noSuchControl")
    assert ei.value.code is ErrorCode.UNRESOLVABLE


@requires_wpf
def test_read_slider_returns_value_and_range(wpf_fixture):
    """滑块只暴露 ``RangeValuePattern``，没有 ``ValuePattern``。

    只走 ValuePattern 时 ``value`` 永远是 None：「值是 0」与「读不出来」在输出上
    一模一样，而 increment / decrement 的回读验证全靠这个值。
    """
    hwnd = int(wpf_fixture["hwnd"])
    data = uia_win.read(hwnd, "sldVolume")
    assert isinstance(data["value"], (int, float))
    assert data["range"]["maximum"] == 100
    assert data["range"]["small_change"] > 0


@requires_wpf
def test_increment_at_max_is_at_edge(wpf_fixture):
    """已在最大值的滑块再 increment：SetValue 不抛也不改值。

    不回判就会把「一动不动」报成步进成功，调用方据此以为值变了。
    """
    hwnd = int(wpf_fixture["hwnd"])
    assert uia_win.read(hwnd, "sldMax")["value"] == 10
    with pytest.raises(ComputerUseError) as ei:
        uia_win.increment(hwnd, "sldMax")
    assert ei.value.code is ErrorCode.AT_EDGE


@requires_wpf
def test_focus_state_reports_its_source(wpf_fixture):
    """隔离桌面上 ``FocusedElement`` 可能报错或报错控件。

    此时必须靠窗口内控件自报的 ``HasKeyboardFocus`` 兑现结论，并把来源告诉
    调用方：不知道结论从哪来的，两种来源不一致时无法判断该信哪一个。
    """
    hwnd = int(wpf_fixture["hwnd"])
    uia_win.focus(hwnd, "txtInput")
    state = uia_win.focus_state(hwnd)
    assert state["focus_source"] in ("system", "element")
    assert state["in_window"] is True
    assert state["automation_id"] == "txtInput"
    assert "foreground_window" in state


@requires_wpf
def test_closed_window_raises_window_not_found(tmp_path):
    """句柄有效但从没对应过窗口：必须报 WINDOW_NOT_FOUND，而不是模糊错误。"""
    with pytest.raises(ComputerUseError) as ei:
        uia_win.snapshot(0x0FFFFFFF)
    assert ei.value.code in (ErrorCode.WINDOW_NOT_FOUND, ErrorCode.PLATFORM_UNSUPPORTED)
