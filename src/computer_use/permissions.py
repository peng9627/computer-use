"""平台权限/能力探测（macOS 的 TCC；Windows 无 TCC）。

必须在主流程开始前显式检查，不要静默降级成"空树"。
Windows 没有「辅助功能」「屏幕录制」这两道授权关卡，但也没有 AX：
所以 Windows 的 ``accessibility`` 恒为 False，这是**能力缺失**而非权限拒绝。
它的语义通道是 UI Automation（``platform.can_uia()``）——同样是语义树，
只是另一套 IPC 与元素模型，所以这个字段为 False 并不意味着只能看图。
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

WINDOWS_NO_AX_NOTE = (
    "Windows 没有 macOS 的 Accessibility（AX）树；语义通道是 UI Automation（UIA）："
    "can_uia() 为真时 get_ui_tree 会直接返回 channel=\"uia\" 的树，e* 编号可直接 act，"
    "走 IPC 不产生输入事件。只有 UIA 也不可用时才退到视觉通道："
    "get_ui_tree(force_vision=true) → register_points → act。"
)

#: UIA 就位时给调用方的自述。与上面分开写：这句会落进 ``permissions`` 的 ``note``，
#: 调用方照它决定「先试语义树还是直接看图」。写成「暂未实现 UIA」会让模型一上来
#: 就放弃语义树去登记坐标——那条路更慢、更脆，桌面不可见时根本走不通。
WINDOWS_UIA_NOTE = (
    "Windows 没有 AX，语义通道是 UI Automation（UIA）：accessibility=false 表示"
    "「系统没有这套接口」而非「未授权」，不需要去系统设置里勾选任何东西。"
    "UIA 采集失败时才会降级为视觉通道（截图 + register_points）。"
)


@dataclass
class PermissionState:
    accessibility: bool
    screen_recording: bool
    #: 非 macOS 平台的能力说明；macOS 上为空字符串。
    note: str = ""

    @property
    def ok(self) -> bool:
        """这台机器是否至少有一条可用的操作通道。

        macOS 要求 AX 与屏幕录制都就位：语义动作走 AX，视觉校验与兜底走截图。
        Windows 没有 AX（``accessibility`` 恒为 False），判据必须换成
        「UIA 可用 或 能截图」——沿用 macOS 的公式会让 ``ok`` 在这里永远是
        False，而 ``permissions`` 工具的返回正是靠它告诉调用方「能不能开工」，
        一个恒假的值等于把 Windows 判定成完全不可用。
        """
        from . import platform as plat

        if plat.WINDOWS:
            return plat.can_uia() or self.screen_recording
        return self.accessibility and self.screen_recording

    def to_dict(self) -> dict:
        from . import platform as plat

        out: dict = {
            "accessibility": self.accessibility,
            "screen_recording": self.screen_recording,
            "platform": plat.name(),
        }
        if self.note:
            out["note"] = self.note
        return out


def check_accessibility() -> bool:
    """是否能用 Accessibility 树。

    ``AXIsProcessTrusted`` 只反映当前进程，且不会弹出授权对话框。
    Windows 侧恒为 False：不是没授权，而是根本没有这套接口。
    """
    from . import platform as plat

    if not plat.MACOS:
        return False
    try:
        import ApplicationServices as AS
    except ImportError:
        return False
    return bool(AS.AXIsProcessTrusted())


def check_screen_recording() -> bool:
    """是否有截屏能力。

    macOS 没有直接 API：先用 ``CGPreflightScreenCaptureAccess``（10.15+），
    失败再退回截图探测。Windows 的 PrintWindow 不需要额外授权，只要 GDI 可用。
    """
    from . import platform as plat

    if plat.WINDOWS:
        return plat.can_screenshot()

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
    """要求 AX 可用；不可用时区分「平台不支持」与「未授权」。"""
    if check_accessibility():
        return
    from . import platform as plat

    if not plat.can_accessibility():
        # 平台不支持时 hint 要给「下一步走哪条路」：Windows 上 UIA 在位就指 UIA，
        # UIA 也不在位才谈视觉兜底。两者都写着「用视觉」会让调用方跳过语义树。
        hint = WINDOWS_UIA_NOTE if plat.can_uia() else WINDOWS_NO_AX_NOTE
        raise ComputerUseError(
            ErrorCode.PLATFORM_UNSUPPORTED,
            f"当前平台（{plat.name()}）无法提供 Accessibility 树",
            hint,
        )
    raise ComputerUseError(
        ErrorCode.PERMISSION_DENIED,
        "缺少辅助功能权限，无法读取 Accessibility 树或注入事件",
        ACCESSIBILITY_HINT,
    )


def require_screen_recording() -> None:
    if check_screen_recording():
        return
    from . import platform as plat

    if plat.WINDOWS:
        raise ComputerUseError(
            ErrorCode.PLATFORM_UNSUPPORTED,
            "当前环境无法使用 GDI 截图（PrintWindow 不可用）",
            "确认不是在无图形界面的会话中运行",
        )
    raise ComputerUseError(
        ErrorCode.PERMISSION_DENIED,
        "缺少屏幕录制权限，截图将为空",
        SCREEN_RECORDING_HINT,
    )


def inspect() -> PermissionState:
    from . import platform as plat

    note = ""
    if plat.WINDOWS:
        # UIA 装上了就说 UIA，装不上才谈视觉兜底；两种情况的说辞不能混用。
        note = WINDOWS_UIA_NOTE if plat.can_uia() else WINDOWS_NO_AX_NOTE
    elif not plat.MACOS:
        note = "当前平台没有 Accessibility 树，请使用视觉通道。"
    return PermissionState(
        accessibility=check_accessibility(),
        screen_recording=check_screen_recording(),
        note=note,
    )