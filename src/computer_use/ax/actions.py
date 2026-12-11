"""AX 语义动作执行。

语义动作（press / set_value / focus）直接让控件执行其动作，
不产生系统级输入事件，因此不存在误触其他窗口的风险。
"""

from __future__ import annotations

import time

from ..types import (
    Action,
    ActionResult,
    ComputerUseError,
    ErrorCode,
    Target,
    SEMANTIC_ACTIONS,
)

A_PRESS = "AXPress"
A_CONFIRM = "AXConfirm"
A_INCREMENT = "AXIncrement"
A_DECREMENT = "AXDecrement"

A_VALUE = "AXValue"
A_FOCUSED = "AXFocused"


def _AS():
    from .. import platform as plat

    # 先做能力判定再 import：在 Windows 上 ``import ApplicationServices`` 失败，
    # 直接把 ImportError 翻成「pip install pyobjc」会让调用方以为装个包就能用，
    # 而这里根本没有可用的 AX 实现（Windows 的辅助功能是另一套 UIA）。
    plat.require_accessibility()
    from .provider import _AS as _inner

    return _inner()


def _ax_err_code(code) -> int | None:
    """把 AXUIElementCopy*/Perform* 返回的 AXError 常量转成整数。

    pyobjc 下这些常量可能是 int、可能是 NSObject 包装（_NSEnum），
    也可能是 AXError 子类实例，必须统一归一到 int 再比较，
    否则 `err == 0` 在某些常量上会静默判假，把成功当失败。
    """
    try:
        return int(code)
    except Exception:
        return None


def _err_ok(code) -> bool:
    n = _ax_err_code(code)
    return n is not None and n == 0


def perform(el, action_name: str) -> bool:
    AS = _AS()
    try:
        return _err_ok(AS.AXUIElementPerformAction(el, action_name))
    except Exception:
        return False


def set_attr(el, attr: str, value) -> bool:
    AS = _AS()
    try:
        return _err_ok(AS.AXUIElementSetAttributeValue(el, attr, value))
    except Exception:
        return False


def execute(target: Target, action: Action, value: str | None) -> ActionResult:
    """执行一个语义动作。

    调用方（dispatcher）保证 target.kind == "ax" 且 action 属于 SEMANTIC_ACTIONS。
    """
    started = time.perf_counter()
    el = target.native
    if el is None:
        raise ComputerUseError(
            ErrorCode.STALE_ELEMENT,
            f"元素 {target.element_id} 的 AX 引用已失效",
            "重新调用 get_ui_tree 获取最新树",
        )

    ok = False
    detail = ""

    if action == "press":
        ok = perform(el, A_PRESS) or perform(el, A_CONFIRM)
        detail = "AXPress" if ok else "AXPress 失败"

    elif action == "set_value":
        if value is None:
            raise ComputerUseError(
                ErrorCode.ACTION_UNSUPPORTED, "set_value 需要提供 value 参数"
            )
        ok = set_attr(el, A_VALUE, value)
        detail = "AXValue 赋值" if ok else "AXValue 不可写"

    elif action == "focus":
        ok = set_attr(el, A_FOCUSED, True)
        detail = "AXFocused" if ok else "无法设置焦点"

    elif action == "increment":
        ok = perform(el, A_INCREMENT)
        detail = "AXIncrement" if ok else "AXIncrement 失败"

    elif action == "decrement":
        ok = perform(el, A_DECREMENT)
        detail = "AXDecrement" if ok else "AXDecrement 失败"

    else:
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"动作 {action} 不属于语义动作集 {SEMANTIC_ACTIONS}",
        )

    return ActionResult(
        ok=ok,
        element_id=target.element_id,
        action=action,
        channel="ax",
        elapsed_ms=(time.perf_counter() - started) * 1000,
        detail=detail,
    )


def supports_action(el, action: Action) -> bool:
    from .provider import actions_of

    if action == "set_value":
        # 有 AXValue 属性且可写即认为支持（AXUIElementIsAttributeSettable 更严谨）
        AS = _AS()
        try:
            err, settable = AS.AXUIElementIsAttributeSettable(el, A_VALUE, None)
            return _err_ok(err) and bool(settable)
        except Exception:
            return False

    mapping = {
        "press": {A_PRESS, A_CONFIRM},
        "increment": {A_INCREMENT},
        "decrement": {A_DECREMENT},
        "focus": set(),
    }
    need = mapping.get(action)
    if need is None:
        return False
    if action == "focus":
        return True
    return bool(need & set(actions_of(el)))