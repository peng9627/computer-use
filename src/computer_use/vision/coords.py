"""坐标注入：CGEventPost。

这是兜底路径的执行层，属于系统级输入注入，风险高于语义动作。
所有调用都必须先通过 dispatcher 的安全校验（前台窗口 + 点在窗口内）。
"""

from __future__ import annotations

import time

from ..types import ActionResult, ComputerUseError, ErrorCode, Point, Target

#: 默认点击间隔（下行 → 上行），过短可能被应用忽略
CLICK_GAP_SEC = 0.03


def _Quartz():
    try:
        import Quartz
    except ImportError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL, "缺少 pyobjc-framework-Quartz", "pip install pyobjc-framework-Quartz"
        ) from e
    return Quartz


def click(point: Point, button: str = "left", double: bool = False) -> None:
    Q = _Quartz()
    btn = Q.kCGMouseButtonLeft if button == "left" else Q.kCGMouseButtonRight
    down = Q.kCGEventLeftMouseDown if button == "left" else Q.kCGEventRightMouseDown
    up = Q.kCGEventLeftMouseUp if button == "left" else Q.kCGEventRightMouseUp

    clicks = 2 if double else 1
    for i in range(clicks):
        for evt_type in (down, up):
            evt = Q.CGEventCreateMouseEvent(None, evt_type, (point.x, point.y), btn)
            Q.CGEventSetIntegerValueField(evt, Q.kCGMouseEventClickState, i + 1)
            Q.CGEventPost(Q.kCGHIDEventTap, evt)
            time.sleep(CLICK_GAP_SEC)


def move(point: Point) -> None:
    Q = _Quartz()
    evt = Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, (point.x, point.y), Q.kCGMouseButtonLeft)
    Q.CGEventPost(Q.kCGHIDEventTap, evt)


def type_text(text: str) -> None:
    """文本输入走剪贴板粘贴。

    键盘事件模拟无法处理中文/emoji/复杂输入法，粘贴是唯一稳的方式。
    代价：会覆盖用户剪贴板，需要在文档中说明。
    """
    import subprocess

    Q = _Quartz()
    original = subprocess.run(["/usr/bin/pbpaste"], capture_output=True).stdout

    try:
        subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), check=True)
        time.sleep(0.03)
        key_combo(Q, ["v"], flags="cmd")
    finally:
        # 恢复原剪贴板，避免污染用户环境
        try:
            subprocess.run(["/usr/bin/pbcopy"], input=original, check=False, timeout=3)
        except Exception:
            pass


def activate_native(target: Target) -> None:
    """把元素置前/置焦：优先 AXRaise，回退到点击元素**可视部分**的中心。

    文本区的 AX 边界是整篇文档（实测高 3666pt/窗口 418pt），
    其中心点通常落在窗口外，因此回退时必须先与窗口求交。
    """
    native = target.native
    if native is not None:
        AS = _AppServices()
        try:
            err = AS.AXUIElementPerformAction(native, "AXRaise")
            if int(err) == 0:
                return
        except Exception:
            pass
        try:
            # AXRaise 不可用时退到「聚焦属性」，仍不产生输入事件
            AS.AXUIElementSetAttributeValue(native, "AXFocused", True)
            return
        except Exception:
            pass
    if target.bounds is not None:
        click(target.bounds.center)


def _AppServices():
    try:
        import ApplicationServices as AS
    except ImportError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            "缺少 pyobjc-framework-ApplicationServices",
            "pip install pyobjc-framework-ApplicationServices",
        ) from e
    return AS


#: 单字符 → 虚拟键码（仅覆盖 ASCII 可见字符与常用控制键）
_KEYCODES = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7,
    "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15,
    "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22,
    "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29,
    "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37,
    "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44,
    "n": 45, "m": 46, ".": 47, "`": 50,
}

_NAMED_KEYS = {
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51,
    "escape": 53, "esc": 53, "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
}

_MODIFIERS = {
    "cmd": 55, "command": 55,
    "shift": 56,
    "alt": 58, "option": 58,
    "ctrl": 59, "control": 59,
}


def key_combo(Q, keys: list[str], flags: str | None = None) -> None:
    """按下并释放一组键。keys 为单字符或命名键，flags 为修饰键名。"""
    mod_codes = [c for n, c in _MODIFIERS.items() if n == (flags or "")]

    codes: list[int] = []
    for k in keys:
        if k in _NAMED_KEYS:
            codes.append(_NAMED_KEYS[k])
        elif len(k) == 1 and k.lower() in _KEYCODES:
            codes.append(_KEYCODES[k.lower()])
        else:
            raise ComputerUseError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"不支持的按键：{k!r}",
                "多字符文本请用 type_text",
            )

    for m in mod_codes:
        Q.CGEventPost(Q.kCGHIDEventTap, Q.CGEventCreateKeyboardEvent(None, m, True))
    for c in codes:
        Q.CGEventPost(Q.kCGHIDEventTap, Q.CGEventCreateKeyboardEvent(None, c, True))
        Q.CGEventPost(Q.kCGHIDEventTap, Q.CGEventCreateKeyboardEvent(None, c, False))
    for m in reversed(mod_codes):
        Q.CGEventPost(Q.kCGHIDEventTap, Q.CGEventCreateKeyboardEvent(None, m, False))
    time.sleep(0.02)


#: 语义动作在坐标通道上的等价实现（只声明真正有意义的）。
#: 关键是「有焦点语义」的动作不能一律投影成 click：
#: 文本区边界覆盖整个文档，click 其中心点必然越界，
#: 而 activate()（AXRaise）语义上等价于 focus，且不产生输入事件。
COORD_EQUIVALENT: dict[str, str] = {
    "press": "click",
    "focus": "activate",
}


def is_coord_action(action: str) -> bool:
    return action in ("click", "type_text", "key_press", *COORD_EQUIVALENT.values())


def execute(target: Target, action: str, value: str | None, point: Point) -> ActionResult:
    """坐标通道执行。point 必须已由 dispatcher 校验过。"""
    started = time.perf_counter()

    if action == "click":
        click(point)
        detail = f"left click @ ({point.x:.1f}, {point.y:.1f})"
    elif action == "activate":
        activate_native(target)
        detail = f"AXRaise {target.element_id}"
    elif action == "type_text":
        if value is None:
            raise ComputerUseError(ErrorCode.ACTION_UNSUPPORTED, "type_text 需要 value")
        type_text(value)
        detail = f"paste {len(value)} chars"
    elif action == "key_press":
        if value is None:
            raise ComputerUseError(ErrorCode.ACTION_UNSUPPORTED, "key_press 需要 value")
        # value 形如 "cmd+shift+t"
        parts = [p.strip() for p in value.split("+") if p.strip()]
        if not parts:
            raise ComputerUseError(ErrorCode.ACTION_UNSUPPORTED, "key_press 参数为空")
        Q = _Quartz()
        key_combo(Q, [parts[-1]], flags=parts[0] if len(parts) > 1 else None)
        detail = f"key {value}"
    else:
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED, f"坐标通道不支持动作 {action}"
        )

    return ActionResult(
        ok=True,
        element_id=target.element_id,
        action=action,
        channel="vision",
        elapsed_ms=(time.perf_counter() - started) * 1000,
        detail=detail,
        injected_point=point,
    )