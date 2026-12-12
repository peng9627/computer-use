"""UIA 语义动作执行层。

与 ``ax.actions`` 同级同职责：调用方（dispatcher）保证 ``target.kind == "ax"``
且动作属于 ``SEMANTIC_ACTIONS``，这里只负责把动作翻译成 UIA 模式调用。

与 AX 的关键差别是**定位方式**：AX 传的是 ``AXUIElement`` 引用，UIA 传的是
``AutomationId`` 字符串。字符串在窗口重建后依然有效（这是 UIA 的好处），但也
可能被别的控件复用，所以过期判定交给 resolver 的 TTL，这里不做二次校验。

为什么不用元素引用而用 AutomationId：UIA 的 ``AutomationElement`` 是 COM 对象，
跨进程只能在持有它的那个 PowerShell 进程里用；把它序列化到 Python 侧没有意义。
每���动作重新起一个桥接进程、用 ID 重新定位，是唯一可行的做法。
"""

from __future__ import annotations

import time

from ..types import (
    ActionResult,
    ComputerUseError,
    ErrorCode,
    SEMANTIC_ACTIONS,
    Target,
    UIA_SEMANTIC_ACTIONS,
)
from . import win as uia_win

#: 有对应 UIA 实现的动作。 ``set_value`` 需要额外参数，``increment`` /
#: ``decrement`` 依赖 ``RangeValuePattern``（不是所有元素都有）。
#: 这里存的是**函数名**而不是函数对象：``from . import win as uia_win``
#: 之后把 ``uia_win.press`` 存进字典等于在 import 期就把函数绑死了，
#: 之后 monkeypatch ``uia_win.press`` 对字典里的副本毫无影响，测试只能改
#: ``_IMPL`` 本身——那证明的不是「execute 会调用桥接」而是「字典里有这个键」。
_IMPL: dict[str, str] = {
    "press": "press",
    "set_value": "set_value",
    "focus": "focus",
    "increment": "increment",
    "decrement": "decrement",
    "scroll": "scroll",
}


def _automation_id_of(target: Target) -> str:
    """从 ``native`` 里取定位键。

    ``label`` 不能当定位键：它是本地化文本（中文系统上叫“八”，英文系统上叫
    “Eight”），换语言就失效。``automation_id`` 是程序标识，跨语言稳定。
    只有当元素确实没有 AutomationId 时才回退到 Name —— 那也是
    ``uia.win`` 里 ``Find-Target`` 的回退顺序，两边必须一致。

    native 是字典但两个键都空时**直接报错**，不拿 ``target.label`` 顶上：
    同名控件完全可能并存（两个「取消」），而且 label 来自 ``tree.build`` 的
    ``name or automation_id`` 合成值，可能根本不是可寻址标识。拿它当键只会
    把「定位不到」变成「点到任意一个同名控件」，后者不会报错。
    """
    ref = target.native
    if isinstance(ref, dict):
        aid = str(ref.get("automation_id") or "").strip()
        if aid:
            return aid
        name = str(ref.get("name") or "").strip()
        if name:
            return name
    elif target.label:
        # 非字典 native 不会来自 UIA 采集；留着只为不把路径堵死。
        return str(target.label)
    raise ComputerUseError(
        ErrorCode.STALE_ELEMENT,
        f"元素 {target.element_id} 缺少 UIA 定位标识",
        "重新调用 get_ui_tree 获取最新树",
    )


def execute(target: Target, action: str, value: str | None, window_id: int) -> ActionResult:
    started = time.perf_counter()
    if action not in SEMANTIC_ACTIONS and action not in UIA_SEMANTIC_ACTIONS:
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"动作 {action} 不属于语义动作集 {SEMANTIC_ACTIONS + UIA_SEMANTIC_ACTIONS}",
        )
    fn_name = _IMPL.get(action)
    if fn_name is None:  # pragma: no cover - SEMANTIC_ACTIONS 与 _IMPL 同步维护
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED, f"UIA 通道未实现动作 {action}"
        )
    # 运行时取属性而不是用 import 期快照：桥接函数可能被替换（测试、降级开关），
    # 绑死会让替换静默失效。
    fn = getattr(uia_win, fn_name)

    automation_id = _automation_id_of(target)
    try:
        if action == "set_value":
            if value is None:
                raise ComputerUseError(
                    ErrorCode.ACTION_UNSUPPORTED, "set_value 需要提供 value 参数"
                )
            data = fn(window_id, automation_id, value)
        elif action == "scroll":
            # 语法必须与坐标通道共用一套：两套「down:3」的解析只会让调用方
            # 在换通道时踩到行为差异，而滚动本身没有通道特有的参数含义。
            from ..vision.coords import parse_scroll

            dy, dx = parse_scroll(value)
            data = fn(window_id, automation_id, dy=dy, dx=dx)
        else:
            data = fn(window_id, automation_id)
    except ComputerUseError as e:
        if e.code is not ErrorCode.TIMEOUT:
            raise
        # 桥接进程超时 ≠ 动作没发生：模式调用是**先执行再回写 JSON**，
        # 进程卡在回写之前时，控件可能已经被 Invoke 过了。
        # 报成失败会让调用方降级成点击 → 同一个按钮被按两次。
        return ActionResult(
            ok=True,
            element_id=target.element_id,
            action=action,
            channel="uia",
            elapsed_ms=(time.perf_counter() - started) * 1000,
            detail=f"UIA {e.message}；动作可能已在应用侧执行，未做降级或重试",
            uncertain=True,
        )

    # detail 刻意带上实际命中的模式（Invoke / Toggle / SelectionItem）：
    # 复选框被 Toggle、列表项被 Select 时，「press 成功了」这句话本身
    # 不提供任何信息，调用方无法判断行为是否符合预期。
    pattern = str(data.get("pattern") or "")
    detail = f"UIA {pattern}" if pattern else f"UIA {action}"
    uncertain = False
    if action == "scroll":
        # 滚动的成败只能靠位移证明，所以 detail 必须带百分比：调用方需要
        # 「滚了多少」而不只是「滚过了」。读不到百分比时如实标 uncertain——
        # 报成功是造假，报失败会诱发重复滚动。
        before_v, after_v = data.get("before_v"), data.get("after_v")
        before_h, after_h = data.get("before_h"), data.get("after_h")
        detail = (
            f"UIA ScrollPattern dy={data.get('dy')} dx={data.get('dx')}"
            f"，垂直 {before_v}→{after_v}%，水平 {before_h}→{after_h}%"
        )
        if data.get("at_edge"):
            detail += "（已到边界）"
        if not data.get("percent_known", True):
            uncertain = True
            detail += "；控件不报进度百分比，位移无法回读验证"
    return ActionResult(
        ok=True,
        element_id=target.element_id,
        action=action,
        channel="uia",
        elapsed_ms=(time.perf_counter() - started) * 1000,
        detail=detail,
        uncertain=uncertain,
    )
