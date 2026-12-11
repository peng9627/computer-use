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

本模块不依赖任何私有 API，只用 Quartz；没装 pyobjc 时抛明确错误。
"""

from __future__ import annotations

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


def list_displays() -> list[Display]:
    """枚举当前活跃的显示器，主屏排在最前。"""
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
