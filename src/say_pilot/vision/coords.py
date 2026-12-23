"""坐标注入：macOS 走 CGEventPost，Windows 走 SendInput。

这是兜底路径的执行层，属于系统级输入注入，风险高于语义动作。
所有调用都必须先通过 dispatcher 的安全校验（前台窗口 + 点在窗口内）。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from typing import Any

from ..types import ActionResult, SayPilotError, ErrorCode, Point, Target
from ..voice import barge_in

#: 默认点击间隔（下行 → 上行），过短可能被应用忽略
CLICK_GAP_SEC = 0.03

# 注入侧的固定延时。全部提成命名常量，理由只有两个：
# 一是这些数值散在十几处时，改一个忘另一个就会让「点击忽灵忽不灵」；
# 二是排障时需要能一眼看到「这次注入到底等了多少」。
# 数值与历史行为完全一致，**改它们会改变真机行为**，不是纯重构。

#: 指针移到目标后、按下之前的稳定期。部分应用要用当前指针位置初始化
#: 点击/拖拽会话，按下事件里自带的坐标反而被忽略。
PRE_CLICK_SETTLE_SEC = 0.01
PRE_DRAG_SETTLE_SEC = 0.02
PRE_SCROLL_SETTLE_SEC = 0.02

#: 滚轮逐格发送时的间隔。一次性大位移会被应用的阻尼/弹性吃掉。
SCROLL_TICK_GAP_SEC = 0.012

#: 组合键/按键序列结束后的稳定期：让宿主把这一串当成一次输入处理完。
KEY_GAP_SEC = 0.02

#: Windows Unicode 逐字注入的间隔。0 会让输入法/搜索框丢字符。
TYPE_CHUNK_GAP_SEC = 0.01

#: 写入剪贴板后到发 Cmd+V 之间的间隔。太快会粘出上一条内容。
PASTE_SETTLE_SEC = 0.03

#: 发完 Cmd+V 到还原剪贴板之间的等待。
#:
#: 不能是 0。粘贴是异步的：Cmd+V 只是把请求投进目标应用的事件队列，应用随后
#: 才去读 NSPasteboard。立刻还原会把剪贴板换成旧内容，应用读到的就是**上一条**
#: 剪贴板数据（更常见的是读到空/旧值），表现是「type_text 返回 ok，文本没进去」，
#: 而且不报错。真机复现（文本编辑，冷启动进程）：等待 0s 连续 4/4 丢失，
#: 0.02s 起稳定落地。给到 0.08s 留足余量，代价是每次粘贴多 80ms。
PASTE_RESTORE_DELAY_SEC = 0.08


def _Quartz():
    from .. import platform as plat

    plat.require_input()
    try:
        import Quartz
    except ImportError as e:  # pragma: no cover - require_input 已拦截
        raise SayPilotError(ErrorCode.INTERNAL, "缺少 Quartz") from e
    return Quartz


#: 测试与嵌入方可显式指定实现，覆盖 ``platform.WINDOWS`` 的判定结果。
#: 取值 ``"win"`` / ``"mac"`` / ``None``（跟随平台）。为什么需要它：单测在
#: Windows 上跑时，``sys.platform`` 是真的 win32，而用例喂进来的是模拟
#: Quartz 的替身 —— 只按平台分派会让替身永远收不到事件。
_PLATFORM_OVERRIDE: str | None = None


def _is_win() -> bool:
    if _PLATFORM_OVERRIDE is not None:
        return _PLATFORM_OVERRIDE == "win"
    from .. import platform as plat

    return plat.WINDOWS


def click(point: Point, button: str = "left", count: int = 1) -> None:
    """在 ``point`` 处点击 ``count`` 次。

    ``count`` 只接受 1~3：三击是「选中整段/整行」的真实场景，再多的连击
    没有稳定的宿主语义，宁可报错也不静默截断——静默截断会让调用方以为
    自己选了 5 次。
    """
    if count < 1 or count > 3:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"点击次数 {count} 超出支持范围",
            "可用 1（click）/ 2（double_click）/ 3（triple_click）",
        )
    if _is_win():
        _win_click(point, button, count)
        return
    _mac_click(point, button, count)


#: 每个鼠标按钮对应的 (按钮号, 按下事件, 抬起事件) 属性名。
#:
#: 中键**不能**复用左键事件再改 button 参数：实测 ``CGEventCreateMouseEvent``
#: 的 button 参数会被写入 ``kCGMouseEventButtonNumber``，但事件类型仍是
#: ``kCGEventLeftMouseDown``，系统按事件类型派发，应用侧看到的就是主键点击。
#: 所以中键必须走 ``kCGEventOtherMouseDown/Up`` + ``kCGMouseButtonCenter``。
_MAC_BUTTONS: dict[str, tuple[str, str, str]] = {
    "left": ("kCGMouseButtonLeft", "kCGEventLeftMouseDown", "kCGEventLeftMouseUp"),
    "right": ("kCGMouseButtonRight", "kCGEventRightMouseDown", "kCGEventRightMouseUp"),
    "middle": ("kCGMouseButtonCenter", "kCGEventOtherMouseDown", "kCGEventOtherMouseUp"),
}


def _mac_click(point: Point, button: str = "left", count: int = 1) -> None:
    if button not in _MAC_BUTTONS:
        # 早期实现是「不是 left 就当 right」，一个拼错的按钮名会变成一次右键点击
        # ——而右键菜单是个有副作用的界面变化。按钮名必须显式校验。
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"不支持的鼠标按钮 {button!r}",
            "可用：left / right / middle",
        )
    Q = _Quartz()
    btn_name, down_name, up_name = _MAC_BUTTONS[button]
    btn = getattr(Q, btn_name)
    down = getattr(Q, down_name)
    up = getattr(Q, up_name)

    for i in range(count):
        barge_in.check()
        for evt_type in (down, up):
            evt = Q.CGEventCreateMouseEvent(None, evt_type, (point.x, point.y), btn)
            # clickState 必须从 1 递增到 count：宿主靠它区分单击/双击/三击。
            # 两次都置 1 会得到两次独立单击，而「两次单击」与「双击」的语义不同。
            Q.CGEventSetIntegerValueField(evt, Q.kCGMouseEventClickState, i + 1)
            Q.CGEventPost(Q.kCGHIDEventTap, evt)
            time.sleep(CLICK_GAP_SEC)


#: 拖拽轨迹的分段数。太少会让应用把「拖」识别成「点击+点击」，
#: 太多则每帧一次 IPC 拖慢整体。15 段在 Finder / 文本选区上实测稳定。
DRAG_STEPS = 15

#: 拖拽中每段之间的间隔（秒）。过快会被应用当作一次跳跃，
#: 需要给宿主足够时间处理 mouseDragged 事件。
DRAG_STEP_GAP_SEC = 0.012


def drag(start: Point, end: Point, button: str = "left") -> None:
    """按下 → 沿直线移动 → 抬起，完成一次拖拽。"""
    if _is_win():
        _win_drag(start, end, button)
        return
    _mac_drag(start, end, button)


def _mac_drag(start: Point, end: Point, button: str = "left") -> None:
    """按下 → 沿直线移动 → 抬起，完成一次拖拽。

    三个必须遵守的约束（都是合成事件的常见失效点）：

    1. **按下后必须先小幅移动**再走大位移。原地按住不动直接跳终点，
       Finder 与部分 AppKit 控件会把它当成 click 而非 drag。
    2. **中间帧用 ``kCGEventLeftMouseDragged`` 而不是 MouseMoved**。
       MouseMoved 不带按键状态，宿主不会进入拖拽循环。
    3. **抬起用终点坐标**。用按下点抬起会让应用算出一条回退的轨迹，
       结果是「拖了又弹回原处」。
    """
    Q = _Quartz()
    btn = Q.kCGMouseButtonLeft if button == "left" else Q.kCGMouseButtonRight
    down = Q.kCGEventLeftMouseDown if button == "left" else Q.kCGEventRightMouseDown
    up = Q.kCGEventLeftMouseUp if button == "left" else Q.kCGEventRightMouseUp
    dragged = Q.kCGEventLeftMouseDragged if button == "left" else Q.kCGEventRightMouseDragged

    # 先把指针移到起点：按下事件理论上会自己带坐标，但指针不在那里时
    # 部分应用会用「当前指针位置」而不是事件坐标来初始化拖拽会话。
    move(start)
    time.sleep(PRE_DRAG_SETTLE_SEC)

    barge_in.check()
    position = (start.x, start.y)
    evt = Q.CGEventCreateMouseEvent(None, down, position, btn)
    Q.CGEventPost(Q.kCGHIDEventTap, evt)
    try:
        time.sleep(CLICK_GAP_SEC)
        steps = max(2, DRAG_STEPS)
        for i in range(1, steps + 1):
            barge_in.check()
            t = i / steps
            x = start.x + (end.x - start.x) * t
            y = start.y + (end.y - start.y) * t
            evt = Q.CGEventCreateMouseEvent(None, dragged, (x, y), btn)
            Q.CGEventPost(Q.kCGHIDEventTap, evt)
            position = (x, y)
            time.sleep(DRAG_STEP_GAP_SEC)
    finally:
        evt = Q.CGEventCreateMouseEvent(None, up, position, btn)
        Q.CGEventPost(Q.kCGHIDEventTap, evt)


def move(point: Point) -> None:
    if _is_win():
        _win_move(point)
        return
    Q = _Quartz()
    evt = Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, (point.x, point.y), Q.kCGMouseButtonLeft)
    barge_in.check()
    Q.CGEventPost(Q.kCGHIDEventTap, evt)


def pointer_position() -> Point | None:
    """当前指针的全局逻辑坐标；读不到（无权限 / 平台不支持）返回 None。

    只给本地快命令定位用：`click` 在「当前指针处」点击。读取失败必须返回
    None 让上层拒绝执行，绝不回退到 (0, 0)——那等于往屏幕左上角乱点。
    """
    try:
        if _is_win():
            user32 = _user32()
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                return None
            return Point(float(pt.x), float(pt.y))
        Q = _Quartz()
        event = Q.CGEventCreate(None)
        if event is None:
            return None
        loc = Q.CGEventGetLocation(event)
        return Point(float(loc.x), float(loc.y))
    except Exception:  # noqa: BLE001 - 读不到指针不是异常路径，交给上层报可读错误
        return None


# ---------------------------------------------------------------------------
# Windows：SendInput
# ---------------------------------------------------------------------------

_ULONG_PTR = ctypes.c_size_t

_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1

_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_MOUSEEVENTF_ABSOLUTE = 0x8000
#: 与 ``ABSOLUTE`` 合用才把 0..65535 映射到**整个虚拟桌面**，否则只映射主屏
_MOUSEEVENTF_VIRTUALDESK = 0x4000

_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004

#: 一格滚轮的 delta。Windows 固定 120/格，与鼠标驱动无关。
_WHEEL_DELTA = 120


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("u", _INPUTUNION)]


def _user32() -> Any:
    from ..windows import _ensure_dpi_aware

    _ensure_dpi_aware()
    return ctypes.windll.user32  # type: ignore[attr-defined]


def _send(*inputs: _INPUT) -> None:
    """一次发一批输入事件。

    必须成批发：按下与抬起拆成两次 ``SendInput`` 时，中间可能插入真实用户
    的鼠标移动，应用会看到一条被扭曲的轨迹；成批发送能保证这一组事件在
    事件队列里连续。
    """
    if not inputs:
        return
    from .. import platform as plat

    plat.require_input()
    user32 = _user32()
    user32.SendInput.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_int]
    user32.SendInput.restype = ctypes.c_uint
    arr = (_INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT))
    if sent != len(inputs):
        err = _last_error()
        raise SayPilotError(
            ErrorCode.PERMISSION_DENIED,
            f"SendInput 只注入 {sent}/{len(inputs)} 个事件（Win32 错误 {err}）",
            _inject_hint(err),
        )


def _last_error() -> int:
    """取最近一次 Win32 错误。

    必须用 ``GetLastError()`` 而不是 ``ctypes.get_last_error()``：后者只有在
    ``use_last_error=True`` 加载的 DLL 上才有意义，而 ``windll`` 不是。
    """
    try:
        return int(ctypes.GetLastError())
    except Exception:  # noqa: BLE001
        return 0


def _inject_hint(err: int) -> str:
    """把 SendInput 的失败原因翻译成可执行的建议。

    错误码不能一概而论：5(ACCESS_DENIED) 在普通桌面权限不足与“进程跑在非输入
    桌面的隔离会话里”两种情况下的修法完全不同，混在一起会让调用方白试。
    """
    if err == 5:
        return (
            "ERROR_ACCESS_DENIED：本进程的桌面会话不允许注入输入事件。"
            "常见于：本程序被限制在隔离桌面（如沙箱/服务化会话）中运行，"
            "或目标窗口以更高完整性级别运行。"
            "请在正常登录的用户桌面（交互式会话）中启动本程序；"
            "纯浏览器自动化的场景可以改用 CDP 通道，不需要系统输入注入。"
        )
    if err == 0:
        return (
            "SendInput 被系统静默丢弃（未设置错误码），通常是被 UIPI 拦截。"
            "请以与目标应用相同的完整性级别运行；"
            "纯浏览器自动化的场景可以改用 CDP 通道，不需要系统输入注入。"
        )
    return "检查目标窗口是否已被销毁，以及本进程是否被安全软件限制注入。"


def _mouse_input(x: float, y: float, flags: int, data: int = 0) -> _INPUT:
    return _INPUT(
        type=_INPUT_MOUSE,
        u=_INPUTUNION(
            mi=_MOUSEINPUT(
                dx=int(round(x)),
                dy=int(round(y)),
                mouseData=data & 0xFFFFFFFF,
                dwFlags=flags,
                time=0,
                dwExtraInfo=0,
            )
        ),
    )


def _move_input(point: Point) -> _INPUT:
    # MOUSEEVENTF_ABSOLUTE 的坐标空间是 0..65535（不是像素），且**单独使用时
    # 只映射主屏**：副屏挂在负 origin 时 x<0 会被夹到 0，指针被拉回主屏边缘。
    # 所以必须同时带 MOUSEEVENTF_VIRTUALDESK，并按虚拟桌面换算——这样才与
    # ``_win_move`` 用的 ``SetCursorPos``（虚拟桌面坐标）落在同一个坐标系里。
    user32 = _user32()
    vx_org = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
    vy_org = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
    vw = max(1, user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
    vh = max(1, user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
    vx = int(round((point.x - vx_org) * 65535 / vw))
    vy = int(round((point.y - vy_org) * 65535 / vh))
    return _mouse_input(
        vx, vy, _MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK
    )


def _win_move(point: Point) -> None:
    try:
        from ..windows import _ensure_input_desktop

        _ensure_input_desktop()
    except Exception:  # noqa: BLE001 - 切桌面失败只影响注入能否生效，交由调用方判定
        pass
    # SetCursorPos 比 SendInput 的绝对移动更直接，且不会触发额外的 hover 序列。
    _user32().SetCursorPos(int(round(point.x)), int(round(point.y)))


#: Windows 的按下/抬起标志。中键那对常量早就在表里但从未被调用（死代码），
#: 补齐中键正好把它们接上。
_WIN_BUTTONS: dict[str, tuple[int, int]] = {
    "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
    "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
    "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
}


def _win_click(point: Point, button: str = "left", count: int = 1) -> None:
    if button not in _WIN_BUTTONS:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"不支持的鼠标按钮 {button!r}",
            "可用：left / right / middle",
        )
    _win_move(point)
    time.sleep(PRE_CLICK_SETTLE_SEC)
    down, up = _WIN_BUTTONS[button]
    # 多击靠 Windows 自己的「双击时间」窗口判定：同一批次里的连续 按下/抬起
    # 会被归并成一次双击 / 三击。这里不改成分次 ``SendInput``——
    # 那会把每个事件拆成一次系统调用，反而容易被当成独立单击。
    events: list[_INPUT] = []
    for _ in range(count):
        events.append(_mouse_input(point.x, point.y, down))
        events.append(_mouse_input(point.x, point.y, up))
    _send(*events)


def _win_drag(start: Point, end: Point, button: str = "left") -> None:
    """与 mac 版同样的约束：先小幅移动，中间用带按键状态的移动，终点抬起。"""
    _win_move(start)
    time.sleep(PRE_DRAG_SETTLE_SEC)
    down, up = (
        (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP)
        if button == "left"
        else (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP)
    )
    _send(_mouse_input(start.x, start.y, down))
    time.sleep(CLICK_GAP_SEC)

    steps = max(2, DRAG_STEPS)
    for i in range(1, steps + 1):
        t = i / steps
        x = start.x + (end.x - start.x) * t
        y = start.y + (end.y - start.y) * t
        # 带 MOUSEEVENTF_MOVE 且按键仍处于按下状态 = 拖拽帧。
        # 坐标必须走 ``_move_input`` 归一化：``MOUSEEVENTF_ABSOLUTE`` 的坐标空间
        # 是 0..65535（映射到主屏），直接塞像素值会被当成「屏幕左上角附近」，
        # 拖拽轨迹会整个塌到角落——而按下/抬起在各自事件里带坐标、不受影响，
        # 于是表现为「按下了、抬起在终点，中间什么都没拖到」。
        _send(_move_input(Point(x, y)))
        _user32().SetCursorPos(int(round(x)), int(round(y)))
        time.sleep(DRAG_STEP_GAP_SEC)

    _send(_mouse_input(end.x, end.y, up))


def _key_input(vk: int, scan: int = 0, flags: int = 0, unicode_char: int = 0) -> _INPUT:
    return _INPUT(
        type=_INPUT_KEYBOARD,
        u=_INPUTUNION(
            ki=_KEYBDINPUT(
                wVk=vk,
                wScan=unicode_char if unicode_char else scan,
                dwFlags=flags | (_KEYEVENTF_UNICODE if unicode_char else 0),
                time=0,
                dwExtraInfo=0,
            )
        ),
    )


def _win_scroll(point: Point, dy: int = 0, dx: int = 0, lines: int = 1) -> None:
    """滚轮：正 dy = 向下；Windows 约定正 delta = 向上，所以取反。"""
    _win_move(point)
    time.sleep(PRE_SCROLL_SETTLE_SEC)
    ticks = max(1, lines)
    for _ in range(ticks):
        if dy:
            _send(_mouse_input(point.x, point.y, _MOUSEEVENTF_WHEEL, -dy * _WHEEL_DELTA))
        if dx:
            _send(_mouse_input(point.x, point.y, _MOUSEEVENTF_HWHEEL, dx * _WHEEL_DELTA))
        time.sleep(SCROLL_TICK_GAP_SEC)


#: 仅供 Windows 使用的 VK 码表（与 mac 的硬件键码无关，不能混用）。
_VK_CHARS: dict[str, int] = {
    **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"},
    **{str(i): 0x30 + i for i in range(10)},
    " ": 0x20, "=": 0xBB, "-": 0xBD, ",": 0xBC, ".": 0xBE, "/": 0xBF,
    ";": 0xBA, "'": 0xDE, "[": 0xDB, "]": 0xDD, "\\": 0xDC, "`": 0xC0,
    "+": 0xBB, "<": 0xBC, ">": 0xBE, "?": 0xBF, ":": 0xBA, '"': 0xDE,
    "{": 0xDB, "}": 0xDD, "|": 0xDC, "~": 0xC0, "!": 0x31, "@": 0x32,
    "#": 0x33, "$": 0x34, "%": 0x35, "^": 0x36, "&": 0x37, "*": 0x38,
    "(": 0x39, ")": 0x30, "_": 0xBD,
}

#: 需要按住 Shift 才能打出的字符（与上表重复项以此为准）。
_VK_SHIFTED: dict[str, int] = {
    "!": 0x31, "@": 0x32, "#": 0x33, "$": 0x34, "%": 0x35, "^": 0x36,
    "&": 0x37, "*": 0x38, "(": 0x39, ")": 0x30, "_": 0xBD, "+": 0xBB,
    "{": 0xDB, "}": 0xDD, "|": 0xDC, "~": 0xC0, ":": 0xBA, '"': 0xDE,
    "<": 0xBC, ">": 0xBE, "?": 0xBF,
}

_VK_NAMED: dict[str, int] = {
    "return": 0x0D, "enter": 0x0D, "tab": 0x09, "space": 0x20, "backspace": 0x08,
    "delete": 0x2E, "escape": 0x1B, "esc": 0x1B, "left": 0x25, "up": 0x26,
    "right": 0x27, "down": 0x28, "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22, "insert": 0x2D,
}

#: Windows 的修饰键：cmd 映射到 Win 键，但 **cmd 不提供应用快捷键语义**。
#: 因此 `cmd+c` 在 Windows 上会变成 Win+C（开始菜单），不是复制。执行层不做
#: 语义翻译（那属于调用方的责任），这里只列真实存在且在 Windows 语义下
#: 能直接生效的修饰键：ctrl / alt / shift / win。
_VK_MODIFIERS: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "option": 0x12,
    "opt": 0x12,
    "win": 0x5B,
    "cmd": 0x11,  # 平台口径差异：mac 的 cmd 在 Windows 上等价于 ctrl
    "command": 0x11,
}


def _vk_for(k: str) -> tuple[int, bool]:
    """字符/命名键 → (VK 码, 是否需要 Shift)。"""
    name = k.strip().lower()
    if name in _VK_NAMED:
        return _VK_NAMED[name], False
    if len(name) == 1:
        if name in _VK_SHIFTED:
            return _VK_SHIFTED[name], True
        if name in _VK_CHARS:
            base = _VK_CHARS[name]
            # 大写字母需 Shift
            return base, name.isupper()
    raise SayPilotError(
        ErrorCode.ACTION_UNSUPPORTED,
        f"不支持的按键：{k!r}",
        "可用修饰键：ctrl / shift / alt / win；多字符文本请用 type_text",
    )


def _win_key_combo(keys: list[str], mods: list[str]) -> None:
    """Windows 版 key_combo。与 mac 版同样的「先全部按下、逆序释放」约束。"""
    mod_vks: list[int] = []
    for f in mods:
        vk = _VK_MODIFIERS.get(f.strip().lower())
        if vk is None:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"未知的修饰键：{f!r}（Windows 可用 ctrl / shift / alt / win）",
                "在 Windows 上 cmd 等价于 ctrl，但请直接写 ctrl",
            )
        if vk not in mod_vks:
            mod_vks.append(vk)

    resolved = [_vk_for(k) for k in keys]
    if not resolved:
        raise SayPilotError(ErrorCode.ACTION_UNSUPPORTED, "key_combo 没有主键")

    events: list[_INPUT] = [_key_input(vk) for vk in mod_vks]
    try:
        for vk, need_shift in resolved:
            if need_shift and 0x10 not in mod_vks:
                events.append(_key_input(0x10))  # Shift down
                events.append(_key_input(vk))
                events.append(_key_input(vk, flags=_KEYEVENTF_KEYUP))
                events.append(_key_input(0x10, flags=_KEYEVENTF_KEYUP))
            else:
                events.append(_key_input(vk))
                events.append(_key_input(vk, flags=_KEYEVENTF_KEYUP))
    finally:
        for vk in reversed(mod_vks):
            events.append(_key_input(vk, flags=_KEYEVENTF_KEYUP))
    _send(*events)
    time.sleep(KEY_GAP_SEC)


# ---------------------------------------------------------------------------
# Windows 剪贴板（ctypes 直调，不引第三方库）
# ---------------------------------------------------------------------------

_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002


def _clipboard_snapshot() -> str | None:
    """快照剪贴板文本；不是文本或读不到时返回 None。"""
    user32 = _user32()
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not user32.OpenClipboard(0):
        return None
    try:
        if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
            return None
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _clipboard_set(text: str) -> bool:
    """写入剪贴板文本，成功返回 True。"""
    user32 = _user32()
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]

    # 剪贴板句柄同样是指针宽度，不声明 argtypes 会在 64 位下被当 int 截断。
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL

    buf = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(buf)
    handle = kernel32.GlobalAlloc(_GMEM_MOVEABLE, size)
    if not handle:
        return False
    ptr = kernel32.GlobalLock(handle)
    if not ptr:
        kernel32.GlobalFree(handle)
        return False
    ctypes.memmove(ptr, buf, size)
    kernel32.GlobalUnlock(handle)

    if not user32.OpenClipboard(0):
        kernel32.GlobalFree(handle)
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        # SetClipboardData 成功后所有权归系统，不能再 GlobalFree
        return bool(user32.SetClipboardData(_CF_UNICODETEXT, handle))
    finally:
        user32.CloseClipboard()


def _win_type_text(text: str) -> None:
    """Windows 文本输入。

    优先用 ``KEYEVENTF_UNICODE`` 逐字符注入：它绕过键盘布局与输入法，中文/emoji
    也能直接输入，且**不碰剪贴板**——于是没有「用户的图片剪贴板被换成文本」
    这个副作甧。单批 64 字符发一次，避免一次性几万个事件撑爆输入队列。
    """
    encoded = text
    if not encoded:
        return
    chunk = 64
    for i in range(0, len(encoded), chunk):
        part = encoded[i : i + chunk]
        events: list[_INPUT] = []
        for ch in part:
            if ch == "\n":
                events.append(_key_input(0x0D))
                events.append(_key_input(0x0D, flags=_KEYEVENTF_KEYUP))
                continue
            if ch == "\t":
                events.append(_key_input(0x09))
                events.append(_key_input(0x09, flags=_KEYEVENTF_KEYUP))
                continue
            code = ord(ch)
            if code > 0xFFFF:
                # 超 BMP 字符要拆成两个 UTF-16 代理项，每个发一次
                hi, lo = _surrogates(code)
                for unit in (hi, lo):
                    events.append(_key_input(0, unicode_char=unit))
                    events.append(_key_input(0, unicode_char=unit, flags=_KEYEVENTF_KEYUP))
                continue
            events.append(_key_input(0, unicode_char=code))
            events.append(_key_input(0, unicode_char=code, flags=_KEYEVENTF_KEYUP))
        _send(*events)
        time.sleep(TYPE_CHUNK_GAP_SEC)


def _surrogates(code: int) -> tuple[int, int]:
    code -= 0x10000
    return 0xD800 | (code >> 10), 0xDC00 | (code & 0x3FF)


#: 滚轮单位。macOS 的 line 单位约 10px/格，一格 wheel delta = 1 line。
#: ``scroll()`` 每格发 ``SCROLL_LINES_PER_TICK`` 条 line，避免单次大位移被阻尼吃掉。
SCROLL_LINES_PER_TICK = 3

#: CGEvent 里的 scroll phase 字段。合成事件默认 phase=0（无相位），macOS 的
#: 事件路由会把它当「孤立事件」处理：首个事件常被用于把指针附着到目标视图而丢失，
#: 且不会走连续滚动路径，方向和幅度都不稳定（真机实测）。
#: 给首尾事件打上 Began / Ended、中间事件打 Changed，就变成一次完整的
#: 手势序列，所有事件都会被投递并且被合并成一次平滑滚动。
_SCROLL_PHASE = {"began": 1, "changed": 2, "ended": 4}
_SCROLL_FIELD_PHASE = "kCGScrollWheelEventScrollPhase"
_SCROLL_FIELD_IS_CONTINUOUS = "kCGScrollWheelEventIsContinuous"

#: 合成滚轮事件的原生符号约定：**负值代表内容向上移动（即向下滚动）**。
#: 对外 API 用直觉约定 ``dy > 0`` = 向下，所以内部统一取反一次。
_NATIVE_SIGN = -1


def _make_scroll_event(Q, dy: int, dx: int, phase: str | None):
    """构造一条 line 单位的滚轮事件，可选地设置手势相位与连续标记。"""
    evt = Q.CGEventCreateScrollWheelEvent(
        None, Q.kCGScrollEventUnitLine, 2, dy * SCROLL_LINES_PER_TICK, dx * SCROLL_LINES_PER_TICK
    )
    # 注意：常量名是 kCGScrollWheelEventScrollPhase（不是 ScrollWheelEventScrollPhase，
    # 也不带 “Wheel” 前缀），真机验证过 Quartz 模块里有这个符号。
    if phase is not None:
        Q.CGEventSetIntegerValueField(evt, getattr(Q, _SCROLL_FIELD_PHASE), _SCROLL_PHASE[phase])
        Q.CGEventSetIntegerValueField(evt, getattr(Q, _SCROLL_FIELD_IS_CONTINUOUS), 1)
    return evt


def scroll(point: Point, dy: int = 0, dx: int = 0, lines: int = 1) -> None:
    """在 ``point`` 处滚动。

    ``dy > 0`` 向下（内容上移），``dy < 0`` 向上；``dx`` 同向对应水平滚动。
    """
    if _is_win():
        _win_scroll(point, dy=dy, dx=dx, lines=lines)
        return
    _mac_scroll(point, dy=dy, dx=dx, lines=lines)


def _mac_scroll(point: Point, dy: int = 0, dx: int = 0, lines: int = 1) -> None:
    """macOS 滚动，详见下方实现要点。

    实现要点：

    * 先把鼠标**移到目标点**再滚。滚轮事件不带坐标，作用对象是「指针下方的视图」。
    * 用 `kCGScrollEventUnitLine` 而不是 pixel：pixel 单位在触控板设备上会被
      系统再加速一次，实际位移不可控；line 单位稳定。
    * 分 ``lines`` 次发小事件，而不是一次发巨大的 delta：应用普遍对大单次滚动
      做阻尼/弹性，一次性大位移会滚不到预期位置。
    * 整个序列包上 Began / Changed / Ended 相位。没有相位的孤立滚轮事件会被
      macOS 事件路由丢弃（真机实测：首个事件 100% 丢失，后续事件方向随机）。
    * 符号按原生约定取反，详见 ``_NATIVE_SIGN``。
    """
    Q = _Quartz()
    move(point)
    time.sleep(PRE_SCROLL_SETTLE_SEC)

    ticks = max(1, lines)
    ndy, ndx = dy * _NATIVE_SIGN, dx * _NATIVE_SIGN
    began = False
    try:
        for i in range(ticks):
            barge_in.check()
            phase = "began" if i == 0 else "changed"
            evt = _make_scroll_event(Q, ndy, ndx, phase)
            Q.CGEventPost(Q.kCGHIDEventTap, evt)
            began = True
            time.sleep(SCROLL_TICK_GAP_SEC)
    finally:
        if began:
            evt = _make_scroll_event(Q, 0, 0, "ended")
            Q.CGEventPost(Q.kCGHIDEventTap, evt)


def _snapshot_pasteboard():
    """拍一份剪贴板快照，返回 ``[(uti, data), ...]``（或 None 表示拿不到）。

    为什么不能用 ``pbpaste``：它只读**纯文本**。剪贴板里是图片/文件/富文本时
    返回 0 字节，再拿这 0 字节去 ``pbcopy`` 恢复，就把用户的图片换成一坨空文本了。

    为什么不能用 ``NSPasteboardItem.copy()``：``NSPasteboardItem`` **没有
    ``copyWithZone:``**，调用会抛 ``NSInvalidArgumentException``
    （``-[NSPasteboardItem copyWithZone:]: unrecognized selector``）。
    真机上就是这一行让整个快照函数进 except 返回 None，而 ``_restore_pasteboard``
    对 None 的处理是「什么都不做」——于是每次 ``type_text`` 都把用户的剪贴板
    永久换成了粘贴的文本（实测：写入哨兵 → type_text → 哨兵消失）。

    改成按 UTI 逐个取 ``dataForType:`` 并深拷贝为 ``bytes``，还原时重建条目。
    """
    try:
        from AppKit import NSPasteboard
    except ImportError:
        return None
    try:
        pb = NSPasteboard.generalPasteboard()
        items = pb.pasteboardItems()
        if items is None:
            return []
        snap: list[tuple[str, bytes]] = []
        for item in items:
            types = item.types()
            if not types:
                continue
            for uti in types:
                data = item.dataForType_(uti)
                if data is None:
                    continue
                snap.append((str(uti), bytes(data)))
        return snap
    except Exception:
        return None


def _restore_pasteboard(items) -> None:
    """把快照写回剪贴板。``items is None`` 表示没拿到快照，此时**什么都不做**。

    宁可留下我们写入的文本，也不能用空内容覆盖用户的图片——前者可撤销，
    后者是静默的数据丢失。
    """
    if items is None:
        return
    try:
        from AppKit import NSPasteboard, NSPasteboardItem

        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        if not items:
            return
        # 同一 ``writeObjects_`` 调用里的条目会被视作一个多条目粘贴；
        # 快照是按 (uti, data) 摊平的，重新装回同一个 item 实例。
        item = NSPasteboardItem.alloc().init()
        for uti, data in items:
            item.setData_forType_(data, uti)
        pb.writeObjects_([item])
    except Exception:
        pass


def type_text(text: str) -> None:
    """文本输入。

    macOS 走剪贴板粘贴（键盘事件模拟无法处理中文/emoji/复杂输入法）；
    Windows 走 Unicode 字符注入，不碰剪贴板。
    """
    if _is_win():
        _win_type_text(text)
        return
    _mac_type_text(text)


def _mac_type_text(text: str) -> None:
    """macOS 文本输入走剪贴板粘贴。

    代价：会短暂占用剪贴板；结束后按快照还原（含图片、文件等非文本类型）。
    """
    import subprocess

    Q = _Quartz()
    snapshot = _snapshot_pasteboard()
    barge_in.check()

    try:
        subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), check=True)
        time.sleep(PASTE_SETTLE_SEC)
        _mac_key_combo(Q, ["v"], flags="cmd")
        # 必须等目标应用把粘贴请求处理完再还原，否则它读到的是旧剪贴板内容，
        # 结果是一次「成功但没写进去」——见 PASTE_RESTORE_DELAY_SEC 的说明。
        time.sleep(PASTE_RESTORE_DELAY_SEC)
    finally:
        _restore_pasteboard(snapshot)


def activate_native(target: Target, allow_click: bool = True) -> None:
    """把元素置前/置焦：优先 AXRaise，回退到点击元素**可视部分**的中心。

    文本区的 AX 边界是整篇文档（实测高 3666pt/窗口 418pt），
    其中心点通常落在窗口外，因此回退时必须先与窗口求交（由调用方保证）。

    ``allow_click=False``（安静模式）时**绝不**退到点击：AXRaise 失败就如实失败。
    否则一个本该「不打扰」的 activate 会静默变成鼠标注入，落到前台应用身上。

    Windows 没有 AX，也不存在「不打扰地置焦」这个操作：直接用点击就是切台。
    因此安静模式下直接拒绝，而不是默默点击。
    """
    if _is_win():
        if not allow_click:
            raise SayPilotError(
                ErrorCode.NOT_QUIET_CAPABLE,
                f"Windows 上元素 {target.element_id} 无法在不产生输入事件的前提下置焦",
                "传 quiet=false 走点击路径，或改用 CDP 通道连接浏览器",
            )
        if target.bounds is None:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"元素 {target.element_id} 缺少 bounds，无法点击",
                "重新调用 get_ui_tree 获取坐标",
            )
        click(target.bounds.center)
        return

    native = target.native
    if native is not None:
        AS = _AppServices()
        barge_in.check()
        try:
            err = AS.AXUIElementPerformAction(native, "AXRaise")
            if int(err) == 0:
                return
        except Exception:
            pass
        barge_in.check()
        try:
            # AXRaise 不可用时退到「聚焦属性」，仍不产生输入事件。
            # 必须检查返回码：AX 的失败绝大多数是**返回值**而不是异常，
            # 直接 ``return`` 会把一次被明确拒绝的写入报告成「置焦成功」——
            # 实测文本编辑的 AXHelpTag：AXRaise→-25206、AXFocused→-25205，
            # 两者都没生效，结果却是 ok=true / detail="AXRaise e3"。
            if int(AS.AXUIElementSetAttributeValue(native, "AXFocused", True)) == 0:
                return
        except Exception:
            pass
    if not allow_click:
        raise SayPilotError(
            ErrorCode.NOT_QUIET_CAPABLE,
            f"元素 {target.element_id} 无法通过 AXRaise/AXFocused 置前，"
            "安静模式下不允许退化为鼠标点击",
            "该元素可能不在 AX 树里；确认后传 quiet=false 走点击路径",
        )
    if target.bounds is not None:
        click(target.bounds.center)


def _AppServices():
    try:
        import ApplicationServices as AS
    except ImportError as e:
        raise SayPilotError(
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

_MODIFIERS: dict[str, tuple[int, int]] = {
    "cmd": (55, 1 << 20),      # kCGEventFlagMaskCommand
    "command": (55, 1 << 20),
    "shift": (56, 1 << 17),    # kCGEventFlagMaskShift
    "alt": (58, 1 << 19),      # kCGEventFlagMaskAlternate
    "option": (58, 1 << 19),
    "opt": (58, 1 << 19),
    "ctrl": (59, 1 << 18),     # kCGEventFlagMaskControl
    "control": (59, 1 << 18),
    "fn": (63, 1 << 23),       # kCGEventFlagMaskSecondaryFn
}

#: 修饰键的标准书写顺序（Apple 惯例：ctrl → alt → shift → cmd），仅用于审计输出
_MODIFIER_ORDER = ("ctrl", "alt", "shift", "cmd", "fn")


def _resolve_key(k: str) -> int:
    """单个主键/命名键 → 虚拟键码。"""
    name = k.strip().lower()
    if name in _NAMED_KEYS:
        return _NAMED_KEYS[name]
    if len(name) == 1 and name in _KEYCODES:
        return _KEYCODES[name]
    raise SayPilotError(
        ErrorCode.ACTION_UNSUPPORTED,
        f"不支持的按键：{k!r}",
        "可用修饰键：cmd / shift / alt(option) / ctrl / fn；多字符文本请用 type_text",
    )


def parse_combo(expr: str) -> tuple[list[str], list[str]]:
    """把 ``"cmd+shift+t"`` 拆成 ``(["cmd", "shift"], ["t"])``。

    拆点策略：能识别的修饰键进修饰列表，其余都是主键。按 ``+`` 切分，
    **连续分隔符之间的空段视为字面加号**（``"cmd++="`` → cmd 加 + 加 =），
    这样想把加号本身当主键按也能表达。
    """
    mods: list[str] = []
    keys: list[str] = []
    for part in expr.replace(",", " ").split():
        if "+" in part and not part.strip("+"):
            # 整个 token 都是加号：每个 + 都是一个字面加号主键
            keys.extend("+" * len(part))
            continue
        # 保留空段以识别 ``cmd++=`` 这类写法
        raw = part.split("+")
        for i, tok in enumerate(raw):
            tok = tok.strip()
            if not tok:
                # 位于两个非空段之间的空串是字面加号；首尾的空串只是分隔符
                if 0 < i < len(raw) - 1 and raw[i - 1].strip() and raw[i + 1].strip():
                    keys.append("+")
                continue
            if tok.lower() in _MODIFIERS:
                mods.append(tok.lower())
            else:
                keys.append(tok)
    return mods, keys


def normalize_flags(mods: list[str]) -> str:
    """按 Apple 惯例排序并去重，便于日志与审计比对。"""
    seen = {m for m in mods if m in _MODIFIER_ORDER}
    return "+".join(m for m in _MODIFIER_ORDER if m in seen)


def _normalize_combo_args(
    keys: list[str], flags: list[str] | str | None
) -> tuple[list[str], list[str]]:
    """把 ``flags`` 的两种写法收敛成 (主键列表, 修饰键列表)。"""
    if isinstance(flags, str):
        mods, extra = parse_combo(flags)
        return [*keys, *extra], mods
    return list(keys), [str(f).strip().lower() for f in (flags or []) if str(f).strip()]


def key_combo(Q, keys: list[str], flags: list[str] | str | None = None) -> None:
    """按平台分派：mac 走 CGEvent，Windows 走 SendInput。"""
    keys, mods = _normalize_combo_args(keys, flags)
    if _is_win():
        _win_key_combo(keys, mods)
        return
    if Q is None:
        Q = _Quartz()
    _mac_key_combo(Q, keys, flags=mods)


def _mac_key_combo(Q, keys: list[str], flags: list[str] | str | None = None) -> None:
    """按下并释放一组键。

    ``keys`` 是**要按下的主键**（可多个，按顺序连按），``flags`` 是修饰键，
    可以是 ``["cmd", "shift"]``、``"cmd+shift"`` 或 ``"cmd shift"``。

    三个容易踩的点：

    1. 修饰键必须**先全部按下、最后逆序释放**。中途释放会让后面的键失去修饰。
    2. 主键事件要同时设置 ``CGEventFlags``：Chromium 系应用靠 flags 分发快捷键，
       只看物理按键状态会漏掉。
    3. 不认识的修饰键必须报错，不能静默丢弃——早期实现只取 ``flags`` 的第一个词，
       ``cmd+shift+t`` 实际只按了 ``cmd+t``，属于静默错误。

    另外：主键解析与修饰键校验都在**按下任何键之前**完成。一旦修饰键已经按下，
    中途抛异常会让修饰键卡在按下状态，整个系统都用不了——除非用户手动按一下。
    """
    # ——— 全部校验前置，任何一步失败都还没产生事件 ———
    keys, mods = _normalize_combo_args(keys, flags)

    mod_codes: list[int] = []
    mask = 0
    for f in mods:
        entry = _MODIFIERS.get(f)
        if entry is None:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"未知的修饰键：{f!r}",
                "可用：cmd / shift / alt(option) / ctrl / fn",
            )
        code, bit = entry
        if code not in mod_codes:  # cmd 与 command 重复时只按一次
            mod_codes.append(code)
        mask |= bit

    codes = [_resolve_key(k) for k in keys]
    if not codes:
        raise SayPilotError(ErrorCode.ACTION_UNSUPPORTED, "key_combo 没有主键")

    def _post(code: int, down: bool) -> None:
        evt = Q.CGEventCreateKeyboardEvent(None, code, down)
        if mask:
            Q.CGEventSetFlags(evt, mask)
        Q.CGEventPost(Q.kCGHIDEventTap, evt)

    pressed = []
    try:
        for m in mod_codes:
            barge_in.check()
            _post(m, True)
            pressed.append(m)
        for c in codes:
            barge_in.check()
            _post(c, True)
            _post(c, False)
    finally:
        # 即便中途 CGEventPost 抛异常，也要把修饰键放开，否则键盘会卡在组合键状态
        for m in reversed(pressed):
            _post(m, False)
    time.sleep(KEY_GAP_SEC)


#: 语义动作在坐标通道上的等价实现（只声明真正有意义的）。
#: 关键是「有焦点语义」的动作不能一律投影成 click：
#: 文本区边界覆盖整个文档，click 其中心点必然越界，
#: 而 activate()（AXRaise）语义上等价于 focus，且不产生输入事件。
COORD_EQUIVALENT: dict[str, str] = {
    "press": "click",
    "focus": "activate",
}


def is_coord_action(action: str) -> bool:
    return action in (
        "click",
        "right_click",
        "double_click",
        "middle_click",
        "triple_click",
        "scroll",
        "drag",
        "type_text",
        "key_press",
        *COORD_EQUIVALENT.values(),
    )


def parse_drag(value: str | None) -> Point:
    """解析拖拽终点，返回全局逻辑坐标。

    只接受 ``"x,y"`` 绝对坐标，不提供相对位移：拖拽的语义是「从 A 拉到 B」，
    相对量会随元素大小变化而指向意外位置，且无法用 bounds 校验。
    """
    if not value:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            "drag 需要 value 给出终点坐标",
            "格式：\"x,y\"（全局逻辑坐标，与 list_windows 的 bounds 同系）",
        )
    text = value.strip().replace(" ", "")
    if "," not in text:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"drag 终点格式无效：{value!r}",
            "格式：\"x,y\"（全局逻辑坐标）",
        )
    xs, _, ys = text.partition(",")
    try:
        return Point(float(xs), float(ys))
    except ValueError as e:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"drag 终点不是有效数字：{value!r}",
            "格式：\"x,y\"（全局逻辑坐标）",
        ) from e


def parse_scroll(value: str | None) -> tuple[int, int]:
    """解析滚动参数，返回 ``(dy, dx)``（正数向下/向右）。

    支持三种写法：

    * ``None`` / ``"down"`` → 向下 1 页（默认）
    * ``"up"`` / ``"left"`` / ``"right"``
    * ``"down:5"`` → 向下 5 格；``"dx:2"`` → 向右 2 格

    故意不做「无限距离滚动」：滚动必须有上限，否则长列表会一路滚到底。
    """
    if not value:
        return 1, 0
    text = value.strip().lower()
    if ":" in text:
        axis, _, amount = text.partition(":")
        try:
            n = int(amount)
        except ValueError as e:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED, f"scroll 数量不是整数：{amount!r}"
            ) from e
        if axis in ("down", "up"):
            return (n if axis == "down" else -n), 0
        if axis in ("right", "left"):
            return 0, (n if axis == "right" else -n)
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"scroll 方向无效：{axis!r}",
            "可用：up / down / left / right，或 down:3 指定格数",
        )
    if text in ("down", "up"):
        return (1 if text == "down" else -1), 0
    if text in ("right", "left"):
        return 0, (1 if text == "right" else -1)
    raise SayPilotError(
        ErrorCode.ACTION_UNSUPPORTED,
        f"scroll 方向无效：{value!r}",
        "可用：up / down / left / right，或 down:3 指定格数",
    )


def execute(
    target: Target,
    action: str,
    value: str | None,
    point: Point,
    allow_click_fallback: bool = True,
) -> ActionResult:
    """坐标通道执行。point 必须已由 dispatcher 校验过。

    ``allow_click_fallback=False`` 表示调用方在安静模式下运行：任何「本可以纯 IPC 完成、
    却可能退化成鼠标注入」的路径都必须拒绝，而不是悄悄注入（见 ``activate_native``）。
    """
    started = time.perf_counter()

    if action == "click":
        click(point)
        detail = f"left click @ ({point.x:.1f}, {point.y:.1f})"
    elif action == "right_click":
        click(point, button="right")
        detail = f"right click @ ({point.x:.1f}, {point.y:.1f})"
    elif action == "double_click":
        click(point, count=2)
        detail = f"double click @ ({point.x:.1f}, {point.y:.1f})"
    elif action == "triple_click":
        click(point, count=3)
        detail = f"triple click @ ({point.x:.1f}, {point.y:.1f})"
    elif action == "middle_click":
        # 中键常见的两个用途：在新标签页打开链接（浏览器）、粘贴选中内容（X11 传统）。
        # 它同样走系统事件流，因此前台要求与 click 完全相同，不能因为「很少用」就豁免。
        click(point, button="middle")
        detail = f"middle click @ ({point.x:.1f}, {point.y:.1f})"
    elif action == "scroll":
        dy, dx = parse_scroll(value)
        scroll(point, dy=dy, dx=dx)
        detail = f"scroll dy={dy} dx={dx} @ ({point.x:.1f}, {point.y:.1f})"
    elif action == "drag":
        end = parse_drag(value)
        drag(point, end)
        detail = (
            f"drag ({point.x:.1f}, {point.y:.1f}) -> ({end.x:.1f}, {end.y:.1f})"
        )
    elif action == "activate":
        activate_native(target, allow_click=allow_click_fallback)
        detail = f"AXRaise {target.element_id}" if not _is_win() else f"activate {target.element_id}"
    elif action == "type_text":
        if value is None:
            raise SayPilotError(ErrorCode.ACTION_UNSUPPORTED, "type_text 需要 value")
        type_text(value)
        detail = f"paste {len(value)} chars"
    elif action == "key_press":
        if value is None:
            raise SayPilotError(ErrorCode.ACTION_UNSUPPORTED, "key_press 需要 value")
        # value 形如 "cmd+shift+t" / "cmd+t" / "return"
        mods, keys = parse_combo(value)
        key_combo(None, keys, flags=mods)
        detail = f"key {normalize_flags(mods) or '(none)'}+{'+'.join(keys)}"
    else:
        raise SayPilotError(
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
