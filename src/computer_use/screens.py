"""显示器枚举与跨屏坐标换算。

多屏下有三套坐标系，混用是坐标偏位的头号原因：

1. **全局逻辑坐标**（CGEvent / CGWindowList 用的就是它）：单位是 point，
   原点在主屏左上角，**副屏 origin 可能是负数**（副屏放在主屏左侧或上方时）。
2. **显示器逻辑 bounds**：`CGDisplayBounds`，同样是逻辑坐标，直接就是坐标系 1 里的矩形。
3. **物理像素**：`CGDisplayModeGetPixelWidth`（screencapture／截图像素），
   等于 ``逻辑宽度 × 该屏的 backingScaleFactor``。

因此**每块屏的 scale 要各自算**：Retina 2.0 + 外接 1.0 混用时，用主屏 scale 去换算
副屏截图会差一倍。窗口截图（``screencapture -l``）的 scale 本来就是从像素宽度反推的，
天然正确；会出错的是"按屏幕区域截图"和"模型直接给的全局像素坐标"这两类输入，
这里提供统一的换算入口。

本模块不依赖任何私有 API：macOS 走 Quartz；其他平台（Windows 等）退回系统级
显示器枚举，只为保证「目标点是否落在某块真实屏幕上」这道安全校验可用——
Windows 上本来就没有 Quartz，硬依赖会让每一次坐标注入都被误判成「不在任何显示器上」。
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import astuple, dataclass

from .types import ComputerUseError, ErrorCode, Point, Rect


@dataclass(frozen=True)
class Display:
    """一块显示器。"""

    display_id: int
    #: 逻辑坐标 bounds（全局坐标系里就是这块屏占据的矩形）
    bounds: Rect
    #: 物理像素尺寸
    pixel_width: int
    pixel_height: int
    #: 物理像素 / 逻辑点
    scale: float
    #: 是否主屏（全局坐标原点所在的屏）
    is_main: bool = False

    def to_dict(self) -> dict:
        return {
            "display_id": self.display_id,
            "bounds": self.bounds.to_dict(),
            "pixel_size": {"width": self.pixel_width, "height": self.pixel_height},
            "scale": round(self.scale, 4),
            "is_main": self.is_main,
        }

    def contains(self, p: Point) -> bool:
        return self.bounds.contains(p)


def _Quartz():
    try:
        import Quartz
    except ImportError as e:  # pragma: no cover - 环境问题
        raise ComputerUseError(
            ErrorCode.INTERNAL, "缺少 pyobjc-framework-Quartz", "pip install pyobjc-framework-Quartz"
        ) from e
    return Quartz


def _has_quartz() -> bool:
    try:
        import Quartz  # noqa: F401
    except ImportError:
        return False
    return True


# ---------------------------------------------------------------------------
# 非 macOS 回退：Windows 的显示器枚举
# ---------------------------------------------------------------------------

#: ``GetSystemMetrics`` 的系统度量：屏幕大小与虚拟桌面（含负 origin 的副屏）。
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_SM_CMONITORS = 80

#: ``GetDpiForSystem`` 在 Win10 1607+ 才存在；取不到就按 96dpi 处理。
_DEFAULT_DPI = 96


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _windows_displays() -> list[Display]:
    """用 user32 枚举显示器。

    坐标系与 macOS 约定保持一致：**物理像素**、主屏左上角为原点、
    放在主屏左边/上边的副屏 origin 为负。Windows 下鼠标注入同样吃物理像素，
    所以 ``scale`` 恒为 1.0；不做 per-monitor DPI 换算是因为那需要先让进程
    声明 DPI 感知，否则读到的本来就是被系统缩放过的坐标。
    """
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    dc = user32.GetDC(0)
    if not dc:
        raise ComputerUseError(ErrorCode.INTERNAL, "枚举显示器失败（GetDC 返回空）")
    try:
        dpi = _DEFAULT_DPI
        try:
            dpi = int(ctypes.windll.user32.GetDpiForSystem()) or _DEFAULT_DPI
        except (AttributeError, OSError):
            pass
        per_px = dpi / _DEFAULT_DPI  # 例如 150% 环境返回 1.5
        # GetSystemMetrics 报的是逻辑（被缩放过的）单位，乘回去才是物理像素。
        vx = int(user32.GetSystemMetrics(_SM_XVIRTUALSCREEN) * per_px)
        vy = int(user32.GetSystemMetrics(_SM_YVIRTUALSCREEN) * per_px)
        vw = int(user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN) * per_px)
        vh = int(user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN) * per_px)
    finally:
        user32.ReleaseDC(0, dc)

    if vw <= 0 or vh <= 0:
        raise ComputerUseError(ErrorCode.INTERNAL, "枚举显示器失败（虚拟桌面尺寸异常）")

    # 第一块永远是「主屏」：Windows 主屏左上角恒为 (0,0)，其余屏按虚拟桌面框成一块。
    main_w = int(user32.GetSystemMetrics(_SM_CXSCREEN) * per_px)
    main_h = int(user32.GetSystemMetrics(_SM_CYSCREEN) * per_px)
    main = Display(
        display_id=1,
        bounds=Rect(x=0.0, y=0.0, width=float(main_w), height=float(main_h)),
        pixel_width=main_w,
        pixel_height=main_h,
        scale=1.0,
        is_main=True,
    )
    # 只有一块屏时就别再造一个「副屏」：虚拟桌面与主屏完全重合说明没有别的屏，
    # 硬造一块会让 describe_rect 永远报「跨屏」并给出混合 DPI 警告。
    if (vx, vy, vw, vh) == (0, 0, main_w, main_h):
        return [main]

    return [
        main,
        Display(
            display_id=0,
            bounds=Rect(x=float(vx), y=float(vy), width=float(vw), height=float(vh)),
            pixel_width=vw,
            pixel_height=vh,
            scale=1.0,
            is_main=False,
        ),
    ]


def list_displays() -> list[Display]:
    """枚举当前活跃的显示器，主屏排在最前。"""
    if not _has_quartz():
        return _fallback_displays()

    Q = _Quartz()
    err, ids, count = Q.CGGetActiveDisplayList(64, None, None)
    if err != 0 or count == 0:
        raise ComputerUseError(ErrorCode.INTERNAL, f"枚举显示器失败（CGError={err}）")

    main_id = int(Q.CGMainDisplayID())
    out: list[Display] = []
    for did in ids[:count]:
        did = int(did)
        b = Q.CGDisplayBounds(did)
        lw, lh = float(b.size.width), float(b.size.height)
        mode = Q.CGDisplayCopyDisplayMode(did)
        pw = int(Q.CGDisplayModeGetPixelWidth(mode)) if mode else int(Q.CGDisplayPixelsWide(did))
        ph = int(Q.CGDisplayModeGetPixelHeight(mode)) if mode else int(Q.CGDisplayPixelsHigh(did))
        # scale 用像素宽 / 逻辑宽算，别用 NSScreen.backingScaleFactor：
        # 后者在多屏混用时按主屏取值，对副屏不一定正确。
        scale = pw / lw if lw > 0 else 1.0
        out.append(
            Display(
                display_id=did,
                bounds=Rect(x=float(b.origin.x), y=float(b.origin.y), width=lw, height=lh),
                pixel_width=pw,
                pixel_height=ph,
                scale=scale,
                is_main=did == main_id,
            )
        )
    out.sort(key=lambda d: not d.is_main)
    return out


def _fallback_displays() -> list[Display]:
    """没有 Quartz 时的显示器枚举（目前只实现了 Windows）。"""
    if sys.platform == "win32":
        return _windows_displays()
    raise ComputerUseError(
        ErrorCode.INTERNAL,
        f"当前平台（{sys.platform}）没有可用的显示器枚举实现",
        "macOS 请安装 pyobjc-framework-Quartz；Windows 使用系统 API",
    )


def display_at(point: Point, displays: list[Display] | None = None) -> Display:
    """点所在的显示器。点落在所有屏之外时报 OUT_OF_BOUNDS。

    macOS 的多屏布局不保证连续：副屏可以斜挂在主屏上方，屏幕之间留有"空洞"，
    落在空洞里的点不会有任何屏幕接收，事件会被丢弃——这种情况必须显式报错。
    """
    ds = displays if displays is not None else list_displays()
    for d in ds:
        if d.contains(point):
            return d
    layout = "、".join(
        f"({d.bounds.x:.0f},{d.bounds.y:.0f}) {d.bounds.width:.0f}x{d.bounds.height:.0f}" for d in ds
    )
    raise ComputerUseError(
        ErrorCode.OUT_OF_BOUNDS,
        f"点 ({point.x:.1f}, {point.y:.1f}) 不在任何显示器范围内",
        f"当前显示器布局：{layout}。注意副屏 origin 可能为负值",
    )


def scale_at(point: Point, displays: list[Display] | None = None) -> float:
    """点所在显示器的 scale。"""
    return display_at(point, displays).scale


def to_global_pixel(point: Point, displays: list[Display] | None = None) -> Point:
    """全局逻辑坐标 → 该屏的物理像素坐标。

    注意像素坐标是**屏内**的：外接屏拼在主屏左边时，逻辑 x 是负的，
    直接乘 scale 会得到负数，那不是合法的像素位置。
    """
    d = display_at(point, displays)
    return to_display_pixel(d, point)


def from_display_pixel(display: Display, px: float, py: float) -> Point:
    """某块屏的**屏内**像素坐标 → 全局逻辑坐标。

    模型看区域截图时给的是屏内像素，这一步负责还原。
    """
    if display.scale <= 0:
        raise ComputerUseError(ErrorCode.INTERNAL, "显示器 scale 非法")
    return Point(
        x=display.bounds.x + px / display.scale,
        y=display.bounds.y + py / display.scale,
    )


def to_display_pixel(display: Display, point: Point) -> Point:
    """全局逻辑坐标 → 该屏的屏内像素坐标。"""
    return Point(
        x=(point.x - display.bounds.x) * display.scale,
        y=(point.y - display.bounds.y) * display.scale,
    )


def displays_for_rect(rect: Rect, displays: list[Display] | None = None) -> list[Display]:
    """与 ``rect`` 相交的所有显示器，按重合面积从大到小排序。

    窗口跨屏时不能只取「中心点所在那屏」：中心点可能落在两屏之间的空隙，
    也可能在副屏上而窗口大部分在主屏上。两者都会让后续的 scale 判断选错屏。
    """
    ds = displays if displays is not None else list_displays()
    scored: list[tuple[float, Display]] = []
    for d in ds:
        ox = max(0.0, min(rect.x + rect.width, d.bounds.x + d.bounds.width) - max(rect.x, d.bounds.x))
        oy = max(0.0, min(rect.y + rect.height, d.bounds.y + d.bounds.height) - max(rect.y, d.bounds.y))
        area = ox * oy
        if area > 0:
            scored.append((area, d))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [d for _, d in scored]


def describe_rect(rect: Rect, displays: list[Display] | None = None) -> dict:
    """窗口矩形所在的显示环境，用于在视觉通道输出里说清楚 scale 从哪里来。

    这里只描述、不报错：窗口可能有一小部分超出屏幕（悬浮面板、阴影），
    那不是错，但调用方应该知道自己的坐标换算参照的是哪块屏。
    """
    ds = displays if displays is not None else list_displays()
    hits = displays_for_rect(rect, ds)
    info: dict = {
        "displays": [d.to_dict() for d in ds],
        "window_displays": [d.display_id for d in hits],
    }
    if not hits:
        info["warning"] = "窗口与任何显示器都不相交（可能已最小化或拖到屏幕外）"
        return info
    info["primary_display"] = hits[0].display_id
    info["scale"] = round(hits[0].scale, 4)
    scales = {round(d.scale, 4) for d in hits}
    if len(scales) > 1:
        # 跨屏 + 混合 DPI：单一 scale 永远错一半，必须显式提醒。
        info["warning"] = (
            f"窗口跨多块屏且 scale 不同（{sorted(scales)}），"
            "截图像素换算在跨屏边界处会产生误差；建议分窗口操作"
        )
    return info


def fit_rect(
    rect: Rect, displays: list[Display] | None = None, tolerance: float = 2.0
) -> tuple[bool, str, Display | None]:
    """``rect`` 是否**完整**落在某一块显示器内，返回 (是否完整, 说明, 那块屏)。

    为什么必须是「完整」而不是「相交」：窗口截图（``screencapture -l`` /
    ``CGWindowListCreateImage``）在窗口越出屏幕时只交出**屏内那部分**，但
    调用方会按窗口的完整逻辑宽反推 scale——于是整张图的坐标被系统性放缩错。
    实测把窗口拖到只有半边在屏幕上，得到的图与完整窗口的像素宽差一半，
    而 ``scale = 像素宽 / 逻辑宽`` 不会报任何错。

    ``tolerance`` 是给窗口阴影/圆角留的余量：越界 1~2pt 属于正常现象，
    严格相等会把每一个普通窗口都判成异常。

    显示器枚举不可用时返回 ``True``（第三项 ``None``）：那属于「本机缺这项
    能力」，不是「窗口几何异常」，把它当异常会让无 Quartz 的无头环境彻底不能截图。
    """
    try:
        ds = displays if displays is not None else list_displays()
    except ComputerUseError as e:
        return True, f"无法枚举显示器，跳过几何校验：{e.message}", None
    if not ds:
        return True, "没有枚举到显示器，跳过几何校验", None

    for d in ds:
        b = d.bounds
        if (
            rect.x >= b.x - tolerance
            and rect.y >= b.y - tolerance
            and rect.x + rect.width <= b.x + b.width + tolerance
            and rect.y + rect.height <= b.y + b.height + tolerance
        ):
            return True, f"完整位于显示器 {d.display_id}", d

    layout = "、".join(
        f"({d.bounds.x:.0f},{d.bounds.y:.0f}) {d.bounds.width:.0f}x{d.bounds.height:.0f}"
        for d in ds
    )
    hits = displays_for_rect(rect, ds)
    if not hits:
        return False, f"窗口与任何显示器都不相交（显示器：{layout}）", None
    return (
        False,
        f"窗口只有一部分在显示器 {hits[0].display_id} 内（显示器：{layout}），"
        "截图会只包含屏内区域",
        hits[0],
    )


def describe(point: Point, displays: list[Display] | None = None) -> dict:
    """给调用方看的坐标环境说明，用于让模型理解该用哪套坐标。"""
    ds = displays if displays is not None else list_displays()
    try:
        d = display_at(point, ds)
        info: dict = {
            "display_id": d.display_id,
            "scale": round(d.scale, 4),
            "display_bounds": d.bounds.to_dict(),
            "pixel_in_display": dict(zip(("x", "y"), astuple(to_display_pixel(d, point)))),
        }
    except ComputerUseError as e:
        info = {"error": str(e.code), "message": e.message}
    info["displays"] = [x.to_dict() for x in ds]
    info["coordinate_system"] = (
        "全局逻辑坐标：单位为 point，原点主屏左上角，副屏可能为负；"
        "CGEvent 注入与窗口 bounds 都用这套坐标"
    )
    return info
