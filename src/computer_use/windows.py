"""窗口枚举与前台判定（CGWindowList）。

所有 bounds 均为**逻辑坐标**，与 CGEvent 坐标系一致。
截图走的是物理像素，换算在 vision 层完成。
"""

from __future__ import annotations

from .types import ComputerUseError, ErrorCode, Rect, WindowInfo


def _cf_to_float(v) -> float:
    return float(v)


#: 这些窗口层不是"应用窗口"，枚举时必须排除：
#: kCGDesktopWindowLevel 是桌面背景（layer 为 -2147483603），
#: 很多应用（首当其冲是访达）会挂一个全屏桌面窗口，
#: 不排除会让"按 pid 找窗口"拿到一张壁纸而不是真窗口。
_BACKGROUND_LAYERS = {int(-2147483603)}  # kCGDesktopWindowLevel


def _window_level_ok(layer: int) -> bool:
    """常规窗口层（0）或浮动层（1~8，面板/工具窗口）都算应用窗口。"""
    return 0 <= layer <= 8


def _bounds_from_cg(b) -> Rect:
    return Rect(
        x=_cf_to_float(b["X"]),
        y=_cf_to_float(b["Y"]),
        width=_cf_to_float(b["Width"]),
        height=_cf_to_float(b["Height"]),
    )


def list_windows(include_offscreen: bool = False) -> list[WindowInfo]:
    """列出窗口。默认只返回屏幕内的普通应用窗口。

    排除：菜单栏、Dock、通知中心等系统层窗口，桌面背景层窗口，
    以及尺寸为 0 的隐藏窗口。

    返回顺序遵循 CGWindowListCopyWindowInfo 的 z-order（前台在最前），
    调用方取第一个匹配 pid 的窗口即"该应用最靠前的窗口"。
    """
    try:
        import Quartz
    except ImportError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL, "缺少 pyobjc-framework-Quartz", "pip install pyobjc-framework-Quartz"
        ) from e

    option = (
        Quartz.kCGWindowListOptionAll
        if include_offscreen
        else Quartz.kCGWindowListOptionOnScreenOnly
    )
    raw = Quartz.CGWindowListCopyWindowInfo(option, Quartz.kCGNullWindowID) or []

    out: list[WindowInfo] = []
    for w in raw:
        layer = int(w.get("kCGWindowLayer", 0))
        if not _window_level_ok(layer):
            continue
        if not w.get("kCGWindowBounds"):
            continue
        bounds = _bounds_from_cg(w["kCGWindowBounds"])
        if bounds.width <= 60 or bounds.height <= 60:
            # 极小的窗口是 1px 级代理/焦点占位窗口，不是可用界面
            continue

        out.append(
            WindowInfo(
                window_id=int(w.get("kCGWindowNumber", 0)),
                pid=int(w.get("kCGWindowOwnerPID", 0)),
                app=str(w.get("kCGWindowOwnerName", "") or ""),
                title=str(w.get("kCGWindowName", "") or ""),
                bounds=bounds,
                layer=layer,
                on_screen=bool(w.get("kCGWindowIsOnscreen", True)),
            )
        )

    # 保持 z-order：raw 已按前台→后台排好序，这里只把离屏窗口压到后面，
    # 绝不能再按应用名重新排序，否则"第一个匹配 pid 的窗口"就不是最靠前的那个。
    out.sort(key=lambda x: not x.on_screen)
    return out


def list_windows_by_pid(pid: int, include_offscreen: bool = False) -> list[WindowInfo]:
    """按 pid 枚举该应用的窗口，顺序同 :func:`list_windows`（最靠前的在最前）。

    返回空列表有三种可能：进程已退出、应用没有可见窗口、
    或者该应用只挂了桌面背景层窗口（例如只有桌面的访达）。
    """
    return [w for w in list_windows(include_offscreen=include_offscreen) if w.pid == pid]


def frontmost_window_of_pid(pid: int) -> WindowInfo | None:
    """该应用最靠前的窗口；没有可见窗口时返回 None。

    CGWindowList 的返回顺序天然是 z-order，但离屏窗口会被
    :func:`list_windows` 压到末尾，因此这里显式筛掉离屏项再取首个。
    """
    for w in list_windows_by_pid(pid):
        if w.on_screen:
            return w
    return None


def get_window(window_id: int) -> WindowInfo:
    for w in list_windows(include_offscreen=True):
        if w.window_id == window_id:
            return w
    raise ComputerUseError(
        ErrorCode.WINDOW_NOT_FOUND, f"窗口 {window_id} 不存在或已关闭", "调用 list_windows 重新枚举"
    )


def resolve_window(
    window_id: int | None = None, pid: int | None = None
) -> WindowInfo:
    """把「pid 或 window_id」收敛成一个确定的窗口。

    优先级：window_id 精确命中 > pid 的最靠前窗口 > 报错。
    给出 pid 却没有可见窗口时，错误提示里会带上该 pid 的全部窗口（含离屏），
    便于区分「进程不存在」与「窗口全在屏幕外/被最小化」。
    """
    if window_id is not None:
        return get_window(window_id)
    if pid is not None:
        w = frontmost_window_of_pid(pid)
        if w is not None:
            return w
        every = list_windows_by_pid(pid, include_offscreen=True)
        detail = f"（该 pid 共 {len(every)} 个窗口，均不可用）" if every else "（该 pid 没有任何窗口）"
        raise ComputerUseError(
            ErrorCode.WINDOW_NOT_FOUND,
            f"进程 {pid} 没有可用的可见窗口{detail}",
            "确认应用未退出且窗口没有最小化；也可以直接传 window_id",
        )
    raise ComputerUseError(
        ErrorCode.UNRESOLVABLE, "必须提供 window_id 或 pid", "先用 list_windows 枚举窗口"
    )


def frontmost_window() -> WindowInfo | None:
    """当前活跃应用的主窗口。

    注意：list_windows 已按 on_screen 排序，但"最前"需要结合
    kCGWindowListOptionOnScreenOnly 的返回顺序，这里用系统工作区判断。
    """
    try:
        import AppKit
        import Quartz
    except ImportError:
        wins = [w for w in list_windows() if w.on_screen]
        return wins[0] if wins else None

    ws = AppKit.NSWorkspace.sharedWorkspace()
    active = ws.frontmostApplication()
    if active is None:
        return None
    pid = int(active.processIdentifier())
    for w in list_windows():
        if w.pid == pid:
            return w
    return None


def is_front_window(window_id: int) -> bool:
    """坐标注入前的安全校验：目标窗口必须是前台窗口。

    非前台时注入事件可能落到其他应用，属于高危场景。
    """
    fw = frontmost_window()
    return fw is not None and fw.window_id == window_id


def ensure_point_in_window(window: WindowInfo, x: float, y: float, margin: float = 0.0) -> None:
    """注入前校验，防止截图后窗口移位导致点偏到别的应用上。"""
    from .types import Point

    if not window.bounds.contains(Point(x, y), margin=margin):
        raise ComputerUseError(
            ErrorCode.OUT_OF_BOUNDS,
            f"目标点 ({x:.1f}, {y:.1f}) 不在窗口 {window.window_id} 的范围内 {window.bounds}",
            "窗口可能已被移动，请重新获取树/截图后再操作",
        )