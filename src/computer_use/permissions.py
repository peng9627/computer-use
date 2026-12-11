"""TCC 权限探测。

必须在主流程开始前显式检查，不要静默降级成"空树"。
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .types import ComputerUseError, ErrorCode

ACCESSIBILITY_HINT = (
    "在「系统设置 → 隐私与安全性 → 辅助功能」中勾选运行本程序的终端/解释器。"
    "注意：TCC 授权绑定二进制路径，更换 Python 解释器或重建 venv 会重置授权。"
)

SCREEN_RECORDING_HINT = (
    "在「系统设置 → 隐私与安全性 → 屏幕录制」中勾选运行本程序的终端/解释器，"
    "授权后需要完全退出并重启该进程才生效。"
)


@dataclass
class PermissionState:
    accessibility: bool
    screen_recording: bool

    @property
    def ok(self) -> bool:
        return self.accessibility and self.screen_recording

    def to_dict(self) -> dict[str, bool]:
        return {
            "accessibility": self.accessibility,
            "screen_recording": self.screen_recording,
        }


def check_accessibility() -> bool:
    """AXIsProcessTrusted 只反映当前进程，且不会弹出授权对话框。"""
    try:
        import ApplicationServices as AS
    except ImportError:
        return False
    return bool(AS.AXIsProcessTrusted())


def check_screen_recording() -> bool:
    """没有直接 API。用一次极小区域截图，检查是否输出纯黑画面。

    更可靠的做法是结合 CGPreflightScreenCaptureAccess（macOS 10.15+），
    这里优先用它，失败再退回截图探测。
    """
    try:
        import Quartz  # noqa: F401
    except ImportError:
        return False

    try:
        import Quartz

        preflight = getattr(Quartz, "CGPreflightScreenCaptureAccess", None)
        if preflight is not None:
            return bool(preflight())
    except Exception:
        pass

    return _probe_by_capture()


def _probe_by_capture() -> bool:
    """兜底探测：全屏截图并检查是否为"纯黑"。

    注意：macOS 14 下即使没有屏幕录制权限，screencapture 仍会输出
    只含桌面壁纸的图片（体积可达数 MB），因此"文件存在 + 体积够大"
    不能作为已授权的判据。真正的信号是画面里没有任何应用窗口内容。

    更可靠的路径是 CGPreflightScreenCaptureAccess；本函数仅在不支持该
    API 的旧系统上作为近似判断，存在误判可能，因此额外要求调用方
    优先使用 preflight。
    """
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "probe.png"
        try:
            subprocess.run(
                ["/usr/sbin/screencapture", "-x", "-t", "png", str(out)],
                check=True,
                capture_output=True,
                timeout=8,
            )
        except (subprocess.SubprocessError, OSError):
            return False
        if not out.exists() or out.stat().st_size < 100:
            return False

        # 未授权时输出只有壁纸：用平均色近似判断。
        # 已授权时画面包含窗口内容，颜色分布显著更丰富。
        return _has_rich_content(out)


def _has_rich_content(path: Path) -> bool:
    """采样像素统计颜色多样性。

    仅依赖标准库读 PNG 不现实，这里用 sips 降采样成 16x16 BMP 后统计。
    纯壁纸画面在降采样后颜色方差偏小；含窗口内容的画面方差明显更大。
    """
    import struct

    small = path.with_suffix(".bmp")
    try:
        subprocess.run(
            ["/usr/bin/sips", "-s", "format", "bmp", "-z", "16", "16", str(path), "--out", str(small)],
            check=True,
            capture_output=True,
            timeout=10,
        )
    except (subprocess.SubprocessError, OSError):
        return False

    try:
        data = small.read_bytes()
    except OSError:
        return False

    # BMP 头 14 字节 + DIB 头（24 位通常 40 字节），跳过头部取像素
    if len(data) < 54:
        return False
    offset = struct.unpack_from("<I", data, 10)[0]
    pixels = data[offset:]
    if len(pixels) < 300:
        return False

    # 简单统计亮度方差
    vals = pixels[::3][:512]
    if not vals:
        return False
    mean = sum(vals) / len(vals)
    var = sum((v - mean) ** 2 for v in vals) / len(vals)
    return var > 300  # 经验阈值，仅作启发式


def require_accessibility() -> None:
    if not check_accessibility():
        raise ComputerUseError(
            ErrorCode.PERMISSION_DENIED,
            "缺少辅助功能权限，无法读取 Accessibility 树或注入事件",
            ACCESSIBILITY_HINT,
        )


def require_screen_recording() -> None:
    if not check_screen_recording():
        raise ComputerUseError(
            ErrorCode.PERMISSION_DENIED,
            "缺少屏幕录制权限，截图将为空",
            SCREEN_RECORDING_HINT,
        )


def inspect() -> PermissionState:
    return PermissionState(
        accessibility=check_accessibility(),
        screen_recording=check_screen_recording(),
    )