"""窗口枚举与前台判定。

所有 bounds 均为**逻辑坐标**，与该平台的注入坐标系一致：

* macOS：CGWindowList，坐标是 point，与 CGEvent 一致；
* Windows：输入桌面枚举 + DwmGetWindowAttribute，坐标是物理像素，与 SendInput 一致。
  这样做是因为 Windows 上 ``SetCursorPos`` / ``SendInput`` 吃的是物理像素，
  而窗口位置若按 DPI 逻辑单位返回，100% 缩放的机器上没问题、150% 的机器上
  每个点击都会偏到 (x*1.5, y*1.5)——那种 bug 只在别人的机器上出现。

Windows 侧的枚举刻意走 ``OpenInputDesktop`` + ``EnumDesktopWindows``，而不是
``EnumWindows``：``EnumWindows`` 只枚举**当前线程所在桌面**的窗口，当宿主进程
运行在非输入桌面（服务化会话、被隔离的代理会话、多用户快速切换后）时会返回 0 个
窗口，而用户明明看着满屏应用。输入桌面才是"用户真正在用的那个桌面"。

截图走的是各自平台的物理像素，换算在 vision 层完成。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Any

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


# ---------------------------------------------------------------------------
# macOS：CGWindowList
# ---------------------------------------------------------------------------


#: 枚举实现的选择：``"win"`` / ``"mac"`` / ``None``（跟随平台）。
_IMPL_OVERRIDE: str | None = None


def _impl_is_win() -> bool:
    if _IMPL_OVERRIDE is not None:
        return _IMPL_OVERRIDE == "win"
    from . import platform as plat

    return plat.WINDOWS


def _list_windows_cg(include_offscreen: bool) -> list[WindowInfo]:
    import Quartz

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


def _frontmost_cg() -> WindowInfo | None:
    try:
        import AppKit

        pid = int(
            AppKit.NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier()
        )
    except (ImportError, AttributeError):
        return None
    for w in _list_windows_cg(False):
        if w.on_screen and w.pid == pid:
            return w
    return None


# ---------------------------------------------------------------------------
# Windows：输入桌面 + User32
# ---------------------------------------------------------------------------

#: ``OpenInputDesktop`` 的 ``dwDesiredAccess``：只读枚举用 DESKTOP_READOBJECTS。
_DESKTOP_READOBJECTS = 0x0001

#: ``GetUserObjectInformationW`` 的 ``UOI_NAME``。
_UOI_NAME = 2

#: 声明 DPI 感知只需要做一次，且必须在任何窗口坐标 API 之前。
_dpi_declared = False

#: 本线程是否已切到输入桌面（只需成功一次）。
_desktop_attached = False

#: ``GetWindowLongW`` 的索引：样式与扩展样式。
_GWL_STYLE = -16
_GWL_EXSTYLE = -20

#: ``WS_VISIBLE``：不可见窗口（含最小化到托盘的面板）不该出现在列表里。
#: 注意**不**排除 ``WS_DISABLED``：父窗口等待模态对话框时整片变灰，但它是
#: 真实可见、真实占位的界面，调用方仍需要看到它（否则会以为窗口消失了）。
_WS_VISIBLE = 0x10000000

#: ``WS_EX_*``：必须排除的扩展样式。
_WS_EX_NOACTIVATE = 0x08000000  # 不抢焦点的小工具窗（输入法候选、通知气泡）
_WS_EX_TOOLWINDOW = 0x00000080  # 工具窗：无标题栏、不进任务栏
_WS_EX_TRANSPARENT = 0x00000020  # 纯点击穿透的装饰层

#: ``DwmGetWindowAttribute`` 的 ``DWMWA_*``。
_DWMWA_CLOAKED = 14
_DWMWA_EXTENDED_FRAME_BOUNDS = 9

#: UWP 应用的窗口会被 DWM "cloak"（隐藏但仍枚举得到，有句柄也有尺寸，
#: 点上去什么都不会发生）。位掩码含义：APP | SHELL | INHERITED。
_DWM_CLOAKED_MASK = 0x1 | 0x2 | 0x4

#: 与 CG 路径保持一致的最小尺寸，小于它的多半是 1px 级的输入法/焦点占位窗。
_MIN_WINDOW_SIZE = 60

#: 这些窗口类不是"用户应用"，枚举出来只会污染窗口列表：
#: Progman/WorkerW 是桌面本身，Shell_TrayWnd 是任务栏，都是全屏窗口，
#: 留着会让「第一个匹配 pid 的窗口」拿到桌面。
_SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}

#: 最小化窗口的位置是 (-32000, -32000)，这个阈值用来识别它。
_ICONIC_COORD = -30000


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _user32() -> Any:
    _ensure_dpi_aware()
    _ensure_input_desktop()
    return ctypes.windll.user32  # type: ignore[attr-defined]


def _ensure_dpi_aware() -> None:
    """声明本进程 DPI 感知（幂等，失败不抛）。

    未声明时，系统会对窗口坐标做 DPI 虚拟化：150% 缩放的机器上
    ``GetWindowRect`` / ``DwmGetWindowAttribute`` 返回的是被除过 1.5 的
    逻辑值，而 ``SendInput`` 用的是物理像素，于是每个点击都偏 1.5 倍。
    优先 ``PER_MONITOR_AWARE_V2``（多显示器不同缩放时也正确），
    再退回进程级 ``SetProcessDPIAware``。
    """
    global _dpi_declared
    if _dpi_declared:
        return
    _dpi_declared = True
    try:
        # -4 = DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2；Win10 1703+ 才有
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def _ensure_input_desktop() -> bool:
    """把**当前线程**的桌面切到用户在用的输入桌面。

    这是 Windows 移植最关键的一步。宿主进程经常被放进一个隔离桌面
    （实测桌面名形如 ``exebox-XXXX``），在那里：

    * ``EnumWindows`` / ``GetForegroundWindow`` 看不到任何用户窗口；
    * ``SetCursorPos`` / ``SendInput`` 直接失败（ERROR_ACCESS_DENIED）；
    * 而 ``OpenInputDesktop`` + ``EnumDesktopWindows`` 却能看到全部窗口。

    也就是说“能枚举”与“能注入”是两张桌子。只有把线程切到输入桌面，
    ``GetForegroundWindow`` 与 ``SendInput`` 才会生效。

    幂等；失败不抛（拿不到就返回 False，由上层按“无法确认前台”保守处理）。
    """
    global _desktop_attached
    if _desktop_attached:
        return True
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    try:
        handle = user32.OpenInputDesktop(0, False, _DESKTOP_READOBJECTS)
    except (AttributeError, OSError):
        return False
    if not handle:
        return False
    try:
        if not user32.SetThreadDesktop(wintypes.HANDLE(handle)):
            return False
    except (AttributeError, OSError):
        return False
    _desktop_attached = True
    return True


def _open_input_desktop() -> int:
    """打开"用户正在使用的输入桌面"，返回句柄；失败返回 0。

    调用方必须用 :func:`_close_desktop` 释放。
    """
    try:
        handle = _user32().OpenInputDesktop(0, False, _DESKTOP_READOBJECTS)
    except (AttributeError, OSError):
        return 0
    return int(handle or 0)


def _user32_attach_input_desktop() -> Any:
    """同 :func:`_user32`，但不会递归触发桌面切换（内部使用）。"""
    _ensure_dpi_aware()
    return ctypes.windll.user32  # type: ignore[attr-defined]


def _close_desktop(handle: int) -> None:
    if not handle:
        return
    try:
        _user32().CloseDesktop(handle)
    except (AttributeError, OSError):
        pass


def _desktop_name(handle: int) -> str:
    """输入桌面名（通常是 "Default"），只用于排错。"""
    buf = ctypes.create_unicode_buffer(256)
    need = wintypes.DWORD(0)
    try:
        if not _user32_attach_input_desktop().GetUserObjectInformationW(
            handle, _UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(need)
        ):
            return ""
    except (AttributeError, OSError):
        return ""
    return buf.value


def _dwmapi() -> Any:
    """DWM 接口。精简系统上可能不存在，此时退回 ``GetWindowRect``。"""
    try:
        return ctypes.windll.dwmapi  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None


def _window_text(hwnd: int) -> str:
    # 必须先声明 argtypes：64 位下 HWND 是指针宽度，而 ctypes 默认把 Python int
    # 当 c_int 传，句柄的高 32 位会被截掉。被截断的句柄在本进程所在桌面上查不到，
    # 于是 GetWindowTextLengthW 返回 0——表面上就像"所有窗口都没有标题"。
    user32 = _user32()
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    length = int(user32.GetWindowTextLengthW(wintypes.HWND(hwnd)))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(wintypes.HWND(hwnd), buf, length + 1)
    return buf.value


def _window_class(hwnd: int) -> str:
    user32 = _user32()
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value


def _process_image_name(pid: int) -> str:
    """进程可执行文件名（不含扩展名），作为 ``app`` 字段。

    用 ``QueryFullProcessImageNameW`` 而不是 GetModuleFileNameEx：后者要先
    OpenProcess(PROCESS_VM_READ)，很多受保护进程会拒绝；前者只需要
    PROCESS_QUERY_LIMITED_INFORMATION，对大多数进程都可用。
    """
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ""
        name = buf.value.rsplit("\\", 1)[-1]
        return name.rsplit(".", 1)[0] if "." in name else name
    finally:
        kernel32.CloseHandle(handle)


def _window_rect(hwnd: int) -> Rect | None:
    """窗口在屏幕上的**可见**矩形（物理像素）。

    必须优先用 ``DWMWA_EXTENDED_FRAME_BOUNDS``：``GetWindowRect`` 在 Win10+
    会把不可见的阴影/拖拽边框算进去（四周各多 7~8px），按它算出的"窗口内部"
    会包含一圈其实属于桌面的区域，点在边缘就落到别的应用上。
    """
    rect = _RECT()
    dwm = _dwmapi()
    if dwm is not None:
        dwm.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        hr = dwm.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and (rect.right - rect.left) > 0 and (rect.bottom - rect.top) > 0:
            return _rect_to_bounds(rect)
    user32 = _user32()
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return None
    return _rect_to_bounds(rect)


def _rect_to_bounds(r: _RECT) -> Rect:
    return Rect(
        x=float(r.left),
        y=float(r.top),
        width=float(r.right - r.left),
        height=float(r.bottom - r.top),
    )


def _is_cloaked(hwnd: int) -> bool:
    dwm = _dwmapi()
    if dwm is None:
        return False
    value = wintypes.DWORD(0)
    dwm.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwm.DwmGetWindowAttribute.restype = ctypes.c_long
    hr = dwm.DwmGetWindowAttribute(
        wintypes.HWND(hwnd), _DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)
    )
    if hr != 0:
        return False
    return bool(value.value & _DWM_CLOAKED_MASK)


def _ex_style(hwnd: int) -> int:
    # GetWindowLongW 返回 32 位 LONG，扩展样式本身也只有 32 位；
    # 用 W 版本而不是 Ptr 版本可以避开符号扩展与指针宽度差异。
    user32 = _user32()
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    return int(user32.GetWindowLongW(wintypes.HWND(hwnd), _GWL_EXSTYLE))


def _style(hwnd: int) -> int:
    user32 = _user32()
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    return int(user32.GetWindowLongW(wintypes.HWND(hwnd), _GWL_STYLE))


def _window_pid(hwnd: int) -> int:
    user32 = _user32()
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def _is_iconic(hwnd: int) -> bool:
    user32 = _user32()
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    return bool(user32.IsIconic(wintypes.HWND(hwnd)))


def _enum_hwnds() -> list[int]:
    """按 z-order 枚举顶层窗口句柄（输入桌面优先）。

    只在不需要后续查询句柄的场景使用；需要读窗口属性时必须用
    :func:`_enumerate_on_input_desktop`，因为桌面句柄一关闭，从这里拿到的
    HWND 就全部失效（``IsWindow`` 返回 0）。
    """
    hwnds, _live = _enumerate_on_input_desktop()
    return hwnds


def _enumerate_on_input_desktop() -> tuple[list[int], bool]:
    """在**输入桌面句柄存活期间**枚举窗口，返回 (句柄列表, 是否真的用上了输入桌面)。

    为何不能先枚举再关：输入桌面上的 HWND 是相对于那个桌面句柄的，
    ``CloseDesktop`` 之后所有句柄立即失效，后续 ``GetWindowTextW`` /
    ``GetWindowRect`` / ``IsWindow`` 全部失败。所以整个"枚举 + 读属性"
    必须在同一个桌面句柄区间内完成。
    """
    hwnds: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _collect(hwnd, _lparam):
        hwnds.append(int(hwnd) if hwnd else int(hwnd))
        return True

    desktop = _open_input_desktop()
    if desktop:
        try:
            user32 = _user32()
            user32.EnumDesktopWindows.argtypes = [
                wintypes.HANDLE,
                ctypes.c_void_p,
                wintypes.LPARAM,
            ]
            user32.EnumDesktopWindows(desktop, _collect, 0)
        except (AttributeError, OSError):
            hwnds = []
        return hwnds, bool(hwnds)

    return hwnds, False


def _describe(hwnd: int, include_offscreen: bool) -> WindowInfo | None:
    """把句柄翻译成 WindowInfo；不是"应用窗口"就返回 None。"""
    if not (_style(hwnd) & _WS_VISIBLE):
        return None
    ex = _ex_style(hwnd)
    if ex & (_WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW | _WS_EX_TRANSPARENT):
        return None
    if _window_class(hwnd) in _SHELL_CLASSES:
        return None
    if _is_cloaked(hwnd):
        return None
    bounds = _window_rect(hwnd)
    if bounds is None:
        return None

    iconic = _is_iconic(hwnd) or (bounds.x <= _ICONIC_COORD and bounds.y <= _ICONIC_COORD)
    if iconic:
        # 最小化窗口的 bounds 是 (-32000, -32000)：既不在任何屏幕上也不可点。
        # 默认不返回；include_offscreen=True 时返回，但 on_screen=False，
        # 让「窗口全被最小化」与「进程已经退出」能被区分开。
        if not include_offscreen:
            return None
        bounds = Rect(x=0.0, y=0.0, width=0.0, height=0.0)
    elif bounds.width < _MIN_WINDOW_SIZE or bounds.height < _MIN_WINDOW_SIZE:
        return None

    pid = _window_pid(hwnd)
    return WindowInfo(
        window_id=hwnd,
        pid=pid,
        app=_process_image_name(pid),
        title=_window_text(hwnd),
        bounds=bounds,
        layer=0,  # Windows 没有 CG 那套 layer；顶层窗口统一记 0
        on_screen=not iconic,
    )


def _collect_on_desktop(include_offscreen: bool) -> list[WindowInfo] | None:
    """在输入桌面句柄存活期间一次性枚举并读取所有属性。

    返回 None 表示输入桌面打不开（调用方退回 ``EnumWindows`` 路径）。
    """
    hwnds, live = _enumerate_on_input_desktop()
    if not live:
        return None
    return [w for w in (_describe(h, include_offscreen) for h in hwnds) if w]


def _collect_on_thread_desktop(include_offscreen: bool) -> list[WindowInfo]:
    """退回路径：``EnumWindows`` 枚举当前线程所在桌面。"""
    hwnds: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _collect(hwnd, _lparam):
        hwnds.append(int(hwnd) if hwnd else int(hwnd))
        return True

    # EnumWindows 返回 False 只表示"枚举被中途终止"；空列表时 LastError
    # 通常仍是 0，报出来只会误导，交给上层按"没有窗口"处理。
    _user32().EnumWindows(_collect, 0)
    return [w for w in (_describe(h, include_offscreen) for h in hwnds) if w]


def _list_windows_user32(include_offscreen: bool) -> list[WindowInfo]:
    """用户态的窗口枚举。

    顺序沿用枚举结果的 z-order，但**不把它当"谁在前台"的依据**：
    前台必须问 ``GetForegroundWindow``（见 :func:`_frontmost_user32`）。
    """
    out = _collect_on_desktop(include_offscreen)
    if out is None:
        out = _collect_on_thread_desktop(include_offscreen)
    out.sort(key=lambda x: not x.on_screen)
    return out


def _frontmost_user32() -> WindowInfo | None:
    """前台窗口 = ``GetForegroundWindow``。

    拿不到时（本进程运行在被隔离的桌面上，或前台窗口不属于本桌面）
    必须返回 None：``is_front_window`` 会因此保守返回 False，quiet 模式
    的注入会被拒绝，而不是把事件盲目打到别的应用上。
    """
    hwnd = int(_user32().GetForegroundWindow())
    if not hwnd:
        return None
    for w in _list_windows_user32(include_offscreen=True):
        if w.window_id == hwnd:
            return w
    # 前台窗口可能被过滤规则排除（例如无标题的启动器/被 cloak 的窗口）。
    # 这时仍然要认它，否则 is_front_window 会对真正的前台窗口返回 False，
    # 每一次点击都被 NOT_FRONT_WINDOW 挡住，而用户明明就看着那个窗口。
    bounds = _window_rect(hwnd)
    if bounds is None:
        return None
    pid = _window_pid(hwnd)
    return WindowInfo(
        window_id=hwnd,
        pid=pid,
        app=_process_image_name(pid),
        title=_window_text(hwnd),
        bounds=bounds,
    )


# ---------------------------------------------------------------------------
# 公共入口
# ---------------------------------------------------------------------------


def list_windows(include_offscreen: bool = False) -> list[WindowInfo]:
    """列出窗口。默认只返回屏幕内的普通应用窗口。

    排除：系统层窗口（菜单栏/Dock/任务栏）、桌面背景层窗口、无标题工具窗、
    以及尺寸过小的隐藏窗口。

    返回顺序遵循系统 z-order（前台在最前），调用方取第一个匹配 pid 的窗口
    即"该应用最靠前的窗口"。
    """
    from . import platform as plat

    # 实现被显式指定（测试替身）时不查平台能力：裁决权在使用方，不在平台。
    if _IMPL_OVERRIDE is None:
        plat.require_window_enum()
    if _impl_is_win():
        return _list_windows_user32(include_offscreen)
    return _list_windows_cg(include_offscreen)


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
    """按 window_id 查窗口。

    走 ``list_windows``（全量枚举）而不是 ``Win32 GetWindowRect(hwnd)`` 直查：
    后者更快，但会绕过「这个句柄还算不算一个应用窗口」的过滤规则
    （cloaked 的 UWP 幽灵窗口、已销毁的句柄都可能被查到），
    于是截图/注入会作用在一个用户根本看不见的窗口上。
    """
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

    macOS 靠 NSWorkspace 拿当前前台应用的 pid，再在窗口列表里找它；
    Windows 直接问 ``GetForegroundWindow``。两条路都必须真正反映"前台"，
    因为坐标注入前的安全闸门（``is_front_window``）完全靠它。
    """
    from . import platform as plat

    plat.require_window_enum()
    if plat.WINDOWS:
        return _frontmost_user32()
    return _frontmost_cg()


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
