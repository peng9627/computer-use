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


#: 拖拽轨迹的分段数。太少会让应用把「拖」识别成「点击+点击」，
#: 太多则每帧一次 IPC 拖慢整体。15 段在 Finder / 文本选区上实测稳定。
DRAG_STEPS = 15

#: 拖拽中每段之间的间隔（秒）。过快会被应用当作一次跳跃，
#: 需要给宿主足够时间处理 mouseDragged 事件。
DRAG_STEP_GAP_SEC = 0.012


def drag(start: Point, end: Point, button: str = "left") -> None:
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
    time.sleep(0.02)

    evt = Q.CGEventCreateMouseEvent(None, down, (start.x, start.y), btn)
    Q.CGEventPost(Q.kCGHIDEventTap, evt)
    time.sleep(CLICK_GAP_SEC)

    steps = max(2, DRAG_STEPS)
    for i in range(1, steps + 1):
        t = i / steps
        x = start.x + (end.x - start.x) * t
        y = start.y + (end.y - start.y) * t
        evt = Q.CGEventCreateMouseEvent(None, dragged, (x, y), btn)
        Q.CGEventPost(Q.kCGHIDEventTap, evt)
        time.sleep(DRAG_STEP_GAP_SEC)

    evt = Q.CGEventCreateMouseEvent(None, up, (end.x, end.y), btn)
    Q.CGEventPost(Q.kCGHIDEventTap, evt)


def move(point: Point) -> None:
    Q = _Quartz()
    evt = Q.CGEventCreateMouseEvent(None, Q.kCGEventMouseMoved, (point.x, point.y), Q.kCGMouseButtonLeft)
    Q.CGEventPost(Q.kCGHIDEventTap, evt)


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
    坐标必须给，否则事件会落到当前鼠标位置——而那个位置是调用方无法预测的。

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
    time.sleep(0.02)

    ticks = max(1, lines)
    ndy, ndx = dy * _NATIVE_SIGN, dx * _NATIVE_SIGN
    for i in range(ticks):
        phase = "began" if i == 0 else "changed"
        evt = _make_scroll_event(Q, ndy, ndx, phase)
        Q.CGEventPost(Q.kCGHIDEventTap, evt)
        time.sleep(0.012)
    # 结束相位用 delta=0，只负责闭合这次手势
    evt = _make_scroll_event(Q, 0, 0, "ended")
    Q.CGEventPost(Q.kCGHIDEventTap, evt)


def _snapshot_pasteboard():
    """拍一份剪贴板快照，返回可原样写回的条目列表（或 None 表示拿不到）。

    为什么不能用 ``pbpaste``：它只读**纯文本**。剪贴板里是图片/文件/富文本时
    返回 0 字节，再拿这 0 字节去 ``pbcopy`` 恢复，就把用户的图片换成一坨空文本了。
    ``NSPasteboard.pasteboardItems()`` 保留全部 UTI 与数据，才能真正还原。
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
        # copy() 让快照脱离实时剪贴板对象，避免后续写入时被清空
        return [item.copy() for item in items]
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
        from AppKit import NSPasteboard

        pb = NSPasteboard.generalPasteboard()
        pb.clearContents()
        if items:
            pb.writeObjects_(items)
    except Exception:
        pass


def type_text(text: str) -> None:
    """文本输入走剪贴板粘贴。

    键盘事件模拟无法处理中文/emoji/复杂输入法，粘贴是唯一稳的方式。
    代价：会短暂占用剪贴板；结束后按快照还原（含图片、文件等非文本类型）。
    """
    import subprocess

    Q = _Quartz()
    snapshot = _snapshot_pasteboard()

    try:
        subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"), check=True)
        time.sleep(0.03)
        key_combo(Q, ["v"], flags="cmd")
    finally:
        _restore_pasteboard(snapshot)


def activate_native(target: Target, allow_click: bool = True) -> None:
    """把元素置前/置焦：优先 AXRaise，回退到点击元素**可视部分**的中心。

    文本区的 AX 边界是整篇文档（实测高 3666pt/窗口 418pt），
    其中心点通常落在窗口外，因此回退时必须先与窗口求交（由调用方保证）。

    ``allow_click=False``（安静模式）时**绝不**退到点击：AXRaise 失败就如实失败。
    否则一个本该「不打扰」的 activate 会静默变成鼠标注入，落到前台应用身上。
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
    if not allow_click:
        raise ComputerUseError(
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
    raise ComputerUseError(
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


def key_combo(Q, keys: list[str], flags: list[str] | str | None = None) -> None:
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
    if isinstance(flags, str):
        mods, extra = parse_combo(flags)
        keys = list(keys) + extra
    else:
        mods = [str(f).strip().lower() for f in (flags or []) if str(f).strip()]

    # ——— 全部校验前置，任何一步失败都还没产生事件 ———
    mod_codes: list[int] = []
    mask = 0
    for f in mods:
        entry = _MODIFIERS.get(f)
        if entry is None:
            raise ComputerUseError(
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
        raise ComputerUseError(ErrorCode.ACTION_UNSUPPORTED, "key_combo 没有主键")

    def _post(code: int, down: bool) -> None:
        evt = Q.CGEventCreateKeyboardEvent(None, code, down)
        if mask:
            Q.CGEventSetFlags(evt, mask)
        Q.CGEventPost(Q.kCGHIDEventTap, evt)

    for m in mod_codes:
        _post(m, True)
    try:
        for c in codes:
            _post(c, True)
            _post(c, False)
    finally:
        # 即便中途 CGEventPost 抛异常，也要把修饰键放开，否则键盘会卡在组合键状态
        for m in reversed(mod_codes):
            _post(m, False)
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
    return action in (
        "click",
        "right_click",
        "double_click",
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
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            "drag 需要 value 给出终点坐标",
            "格式：\"x,y\"（全局逻辑坐标，与 list_windows 的 bounds 同系）",
        )
    text = value.strip().replace(" ", "")
    if "," not in text:
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"drag 终点格式无效：{value!r}",
            "格式：\"x,y\"（全局逻辑坐标）",
        )
    xs, _, ys = text.partition(",")
    try:
        return Point(float(xs), float(ys))
    except ValueError as e:
        raise ComputerUseError(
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
            raise ComputerUseError(
                ErrorCode.ACTION_UNSUPPORTED, f"scroll 数量不是整数：{amount!r}"
            ) from e
        if axis in ("down", "up"):
            return (n if axis == "down" else -n), 0
        if axis in ("right", "left"):
            return 0, (n if axis == "right" else -n)
        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"scroll 方向无效：{axis!r}",
            "可用：up / down / left / right，或 down:3 指定格数",
        )
    if text in ("down", "up"):
        return (1 if text == "down" else -1), 0
    if text in ("right", "left"):
        return 0, (1 if text == "right" else -1)
    raise ComputerUseError(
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
        click(point, double=True)
        detail = f"double click @ ({point.x:.1f}, {point.y:.1f})"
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
        detail = f"AXRaise {target.element_id}"
    elif action == "type_text":
        if value is None:
            raise ComputerUseError(ErrorCode.ACTION_UNSUPPORTED, "type_text 需要 value")
        type_text(value)
        detail = f"paste {len(value)} chars"
    elif action == "key_press":
        if value is None:
            raise ComputerUseError(ErrorCode.ACTION_UNSUPPORTED, "key_press 需要 value")
        # value 形如 "cmd+shift+t" / "cmd+t" / "return"
        mods, keys = parse_combo(value)
        key_combo(_Quartz(), keys, flags=mods)
        detail = f"key {normalize_flags(mods) or '(none)'}+{'+'.join(keys)}"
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