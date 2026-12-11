"""窗口截图与像素 ↔ 逻辑坐标换算。

核心难点：screencapture 输出物理像素（Retina 下为 2x），
CGEvent 注入使用逻辑坐标。必须用截图实际宽度反推 scale，
不能假设固定倍数。
"""

from __future__ import annotations

import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ..types import ComputerUseError, ErrorCode, Point, Rect, WindowInfo
from ..windows import get_window


@dataclass
class Capture:
    """一次窗口截图的结果，自带换算所需上下文。"""

    path: Path
    window: WindowInfo
    #: 物理像素宽度
    pixel_width: int
    pixel_height: int
    #: 物理像素 / 逻辑点
    scale: float
    elapsed_ms: float = 0.0

    #: 截图原点是窗口左上角（CGWindowID 模式），因此逻辑偏差为零。
    #: 若改用区域截图模式，需在此记录区域 origin。
    #: 多屏混用时 scale 必须是**窗口所在那块屏**的 scale —— 这里用像素宽度反推，
    #: 天然满足；若改用屏幕级 scale，跨屏会差一倍。

    def pixel_to_logical(self, px: float, py: float) -> Point:
        """窗口内像素坐标 → 全局逻辑坐标。"""
        return Point(
            x=self.window.bounds.x + px / self.scale,
            y=self.window.bounds.y + py / self.scale,
        )

    def logical_to_pixel(self, x: float, y: float) -> Point:
        return Point(
            x=(x - self.window.bounds.x) * self.scale,
            y=(y - self.window.bounds.y) * self.scale,
        )

    def to_dict(self) -> dict:
        return {
            "path": str(self.path),
            "window_id": self.window.window_id,
            "bounds": self.window.bounds.to_dict(),
            "pixel_size": {"width": self.pixel_width, "height": self.pixel_height},
            "scale": round(self.scale, 4),
        }


def _png_size(path: Path) -> tuple[int, int]:
    """从 PNG 头读 IHDR，避免引入图像库依赖。"""
    with path.open("rb") as f:
        header = f.read(33)
    if len(header) < 33 or header[1:4] != b"PNG":
        raise ComputerUseError(ErrorCode.INTERNAL, f"{path} 不是有效 PNG")
    # IHDR: 8 字节签名 + 4 长度 + 4 类型 + 4 宽 + 4 高
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    return width, height


def capture_window(
    window_id: int,
    out_dir: Path | None = None,
    fmt: str = "png",
) -> Capture:
    """按窗口 ID 截图。

    使用 -l 参数只截该窗口，截图内容不含桌面其他部分，
    因此像素原点即窗口左上角，换算最直接。
    """
    from ..permissions import require_screen_recording

    require_screen_recording()

    win = get_window(window_id)
    target_dir = out_dir or Path(tempfile.mkdtemp(prefix="computer-use-"))
    target_dir.mkdir(parents=True, exist_ok=True)
    out = target_dir / f"win{window_id}_{int(time.time() * 1000)}.{fmt}"

    started = time.perf_counter()
    try:
        subprocess.run(
            ["/usr/sbin/screencapture", "-x", "-o", "-l", str(window_id), "-t", fmt, str(out)],
            check=True,
            capture_output=True,
            timeout=15,
        )
    except subprocess.CalledProcessError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            f"截图失败：{e.stderr.decode(errors='ignore').strip() or e}",
            "检查屏幕录制权限，以及窗口是否仍在屏幕上",
        ) from e
    except subprocess.TimeoutExpired as e:
        raise ComputerUseError(ErrorCode.TIMEOUT, "截图超时") from e

    if not out.exists() or out.stat().st_size < 100:
        raise ComputerUseError(
            ErrorCode.PERMISSION_DENIED,
            "截图输出为空，通常是屏幕录制权限未授予",
            "在「系统设置 → 隐私与安全性 → 屏幕录制」中授权后重启进程",
        )

    pw, ph = _png_size(out)
    if win.bounds.width <= 0 or win.bounds.height <= 0:
        raise ComputerUseError(ErrorCode.WINDOW_NOT_FOUND, f"窗口 {window_id} 尺寸异常")

    scale = pw / win.bounds.width

    return Capture(
        path=out,
        window=win,
        pixel_width=pw,
        pixel_height=ph,
        scale=scale,
        elapsed_ms=(time.perf_counter() - started) * 1000,
    )


def verify_scale(cap: Capture, tolerance: float = 0.05) -> tuple[bool, str]:
    """自检：宽高缩放比是否一致。

    两者不一致说明窗口在截图期间发生尺寸变化，或存在非整数缩放
    （如外接显示器缩放档位），换算会累积误差。
    """
    if cap.window.bounds.height <= 0:
        return False, "窗口高度异常"
    s_w = cap.scale
    s_h = cap.pixel_height / cap.window.bounds.height
    if abs(s_w - s_h) / max(s_w, 1e-9) > tolerance:
        return False, f"宽向 scale={s_w:.3f} 与高向 scale={s_h:.3f} 不一致"
    if abs(s_w - 1.0) > 1e-3 and abs(s_w - 2.0) > 1e-3:
        return True, f"非整数缩放 {s_w:.3f}，请留意坐标精度"
    return True, f"scale={s_w:.3f}"


def project_bounds(cap: Capture, pixel_rect: tuple[float, float, float, float]) -> Rect:
    """视觉模型给出的窗口内像素框 → 全局逻辑坐标框。"""
    px, py, pw, ph = pixel_rect
    p1 = cap.pixel_to_logical(px, py)
    p2 = cap.pixel_to_logical(px + pw, py + ph)
    return Rect(x=p1.x, y=p1.y, width=p2.x - p1.x, height=p2.y - p1.y)