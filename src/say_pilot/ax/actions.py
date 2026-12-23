"""AX 语义动作执行。

语义动作（press / set_value / focus）直接让控件执行其动作，
不产生系统级输入事件，因此不存在误触其他窗口的风险。
"""

from __future__ import annotations

import time
from collections.abc import Iterable

from ..voice import barge_in
from ..types import (
    Action,
    ActionResult,
    SayPilotError,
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

#: 动作执行结果的三态。布尔两态在这里是**不安全**的：
#: 把「不知道」压成「失败」会让上层降级成一次鼠标点击，而那可能是第二次提交。
OK = "ok"
#: 明确被拒绝（不支持该动作 / 属性不可写 / 元素已失效）。动作确定没有发生。
REFUSED = "refused"
#: 消息已经发出，但没拿到确定回执。动作**可能已经在应用侧执行完**。
UNCERTAIN = "uncertain"

#: 这些 AXError 属于「不确定」，不能当成失败处理：
#: * ``-25204 kAXErrorCannotComplete``：应用在消息超时（2s）内没回执。动作多半已生效。
#: * ``-25200 kAXErrorFailure``：系统级失败，语义同样不可判定。
#: 其余错误码（``-25206 kAXErrorActionUnsupported``、``-25202 InvalidUIElement``、
#: ``-25205 AttributeUnsupported`` 等）都是「消息被明确拒绝」，重试或换路径是安全的。
_UNCERTAIN_CODES: frozenset[int] = frozenset({-25204, -25200})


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


def _err_state(code) -> str:
    """AXError → 三态之一。

    不能只用 ``_err_ok``：它把「没回执」与「被拒绝」压成同一个 False，上层于是
    对一次可能已经生效的动作再补一次点击——重复下单就是这么来的。
    """
    n = _ax_err_code(code)
    if n is None:
        # 常量无法归一（异常对象里的非整数），保守当作「不确定」：
        # 声称成功会骗调用方，声称失败会诱发重试。
        return UNCERTAIN
    if n == 0:
        return OK
    if n in _UNCERTAIN_CODES:
        return UNCERTAIN
    return REFUSED


def perform(el, action_name: str) -> str:
    """执行一个 AX 动作，返回三态（``OK`` / ``REFUSED`` / ``UNCERTAIN``）。"""
    AS = _AS()
    barge_in.check()
    try:
        return _err_state(AS.AXUIElementPerformAction(el, action_name))
    except Exception:
        # pyobjc 抛出的异常同样分不清「消息没送达」与「送达后没回执」，
        # 一律按不确定处理，由 dispatcher 决定「先观察再决定」。
        return UNCERTAIN


def set_attr(el, attr: str, value) -> str:
    """设置一个 AX 属性，返回三态。语义同 ``perform``。"""
    AS = _AS()
    barge_in.check()
    try:
        return _err_state(AS.AXUIElementSetAttributeValue(el, attr, value))
    except Exception:
        return UNCERTAIN


def _first_state(tries: Iterable[str]) -> str:
    """按优先级依次尝试，返回第一个非 ``REFUSED`` 的结果（全拒绝则 ``REFUSED``）。

    参数必须是**惰性**可迭代对象（生成器）：传 list 会让备选动作在判定之前
    就全部发出去了——AXPress 超时后仍然补了一次 AXConfirm，等于对一个可能
    已经按下的按钮再按一次，这条改造就形同虚设。

    「不确定」同样要立即停止：没拿到回执时无法排除动作已生效。
    """
    for state in tries:
        if state != REFUSED:
            return state
    return REFUSED


def execute(target: Target, action: Action, value: str | None) -> ActionResult:
    """执行一个语义动作。

    调用方（dispatcher）保证 target.kind == "ax" 且 action 属于 SEMANTIC_ACTIONS。
    """
    started = time.perf_counter()
    el = target.native
    if el is None:
        raise SayPilotError(
            ErrorCode.STALE_ELEMENT,
            f"元素 {target.element_id} 的 AX 引用已失效",
            "重新调用 get_ui_tree 获取最新树",
        )

    state = REFUSED
    detail = ""

    if action == "press":
        # 顺序不能反：AXConfirm 对普通按钮通常不支持，先试它等于白付一次 IPC。
        # 生成器而不是列表：第二个动作只在第一个**被明确拒绝**时才发出。
        state = _first_state(perform(el, name) for name in (A_PRESS, A_CONFIRM))
        detail = {
            OK: "AXPress",
            UNCERTAIN: "AXPress 未收到回执，动作可能已生效",
            REFUSED: "AXPress / AXConfirm 均不可用",
        }[state]

    elif action == "set_value":
        if value is None:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED, "set_value 需要提供 value 参数"
            )
        state = set_attr(el, A_VALUE, value)
        detail = {
            OK: "AXValue 赋值",
            UNCERTAIN: "AXValue 赋值未收到回执，值可能已写入",
            REFUSED: "AXValue 不可写",
        }[state]

    elif action == "focus":
        state = set_attr(el, A_FOCUSED, True)
        detail = {
            OK: "AXFocused",
            UNCERTAIN: "AXFocused 未收到回执，焦点可能已切换",
            REFUSED: "无法设置焦点",
        }[state]

    elif action == "increment":
        state = perform(el, A_INCREMENT)
        detail = {
            OK: "AXIncrement",
            UNCERTAIN: "AXIncrement 未收到回执，值可能已改变",
            REFUSED: "AXIncrement 失败",
        }[state]

    elif action == "decrement":
        state = perform(el, A_DECREMENT)
        detail = {
            OK: "AXDecrement",
            UNCERTAIN: "AXDecrement 未收到回执，值可能已改变",
            REFUSED: "AXDecrement 失败",
        }[state]

    else:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"动作 {action} 不属于语义动作集 {SEMANTIC_ACTIONS}",
        )

    return ActionResult(
        # 「不确定」按成功返回：动作可能真的生效了，报 ok=false 会诱发调用方重试。
        # 是否要重试由调用方根据 uncertain 字段决定（human-in-the-loop）。
        ok=state != REFUSED,
        element_id=target.element_id,
        action=action,
        channel="ax",
        elapsed_ms=(time.perf_counter() - started) * 1000,
        detail=detail,
        uncertain=state == UNCERTAIN,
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
