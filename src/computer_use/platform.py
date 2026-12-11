"""平台能力探测：把「这块能力在当前系统上由谁实现」收敛到一个地方。

为什么需要单独一层：整个项目原本是按 macOS 写的（Quartz / AppKit / screencapture /
sips）。到了 Windows，**同一句 ``import Quartz`` 会出现在七八个模块里**，而每个模块
各自把 ImportError 翻译成「pip install pyobjc-framework-Quartz」——在 Windows 上这句
提示是彻底误导的：装一万遍 pyobjc 也不会有 Quartz，用户会一直照着提示修却永远修不好。

所以这里只回答一个问题：**当前平台能不能做 X，由哪个实现负责**。报错文案按平台生成，
调用方（provider / capture / coords / observer）只问不猜。

约定：

* ``can_*()`` 只探测，不抛异常；
* ``require_*()`` 才抛 ``ComputerUseError``，且错误码是 ``PLATFORM_UNSUPPORTED``：
  它不是参数错误、不是权限问题，重试与换参数都没用；
* 判定 mac 能力时**先看 sys.platform 再看能不能 import**。在 Linux 上装了 pyobjc 也能
  导入 Quartz，但那里既没有窗口服务器也没有 TCC，按「缺依赖」报错同样会误导。
"""

from __future__ import annotations

import ctypes
import sys

from .types import ComputerUseError, ErrorCode

#: 判平台只看这一个值。用 ``sys.platform`` 而不是 ``os.name``：后者只有 posix/nt，
#: 区分不了 macOS 与 Linux，而这两者在无障碍能力上完全不同。
WINDOWS = sys.platform == "win32"
MACOS = sys.platform == "darwin"


def name() -> str:
    """面向用户展示的平台名，与 ``sys.platform`` 一致（win32 / darwin / linux）。"""
    return sys.platform


def _has(mod: str) -> bool:
    """模块能否导入。仅用于探测，导入失败一律当成「没有」，不抛给调用方。"""
    try:
        __import__(mod)
    except Exception:  # noqa: BLE001 - 任何导入期异常都等价于「能力不存在」
        return False
    return True


def has_windll() -> bool:
    """当前解释器是否有 ``ctypes.windll``。

    单独包一层是为了让单测能把 ``ctypes.windll`` 换成假的：直接
    ``AttributeError`` 会把「平台分支没生效」和「测试环境不是 Windows」混在一起。
    """
    return hasattr(ctypes, "windll")


def _missing(message: str, hint: str) -> ComputerUseError:
    return ComputerUseError(ErrorCode.PLATFORM_UNSUPPORTED, message, hint)


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------


def can_accessibility() -> bool:
    """能不能读取无障碍树。

    Windows 侧的无障碍树（UI Automation）与 macOS 的 AX 树是两套完全不同的
    模型（UIA 的控件类型 / 模式 / 层级都不是 AX 那套），移植不是「换个 API」
    而是重写采集器，因此当前明确不支持，由模块文档说明而不是静默返回空树。

    这里只看「有没有实现」，不看用户是否已授权：授权是 ``permissions`` 的事，
    两者混在一起会让「没授权」被报成「平台不支持」。
    """
    return MACOS and _has("ApplicationServices")


def can_screenshot() -> bool:
    if MACOS:
        return _has("Quartz")
    if WINDOWS:
        return has_windll()
    return False


def can_input() -> bool:
    if MACOS:
        return _has("Quartz")
    if WINDOWS:
        return has_windll()
    return False


def can_observer() -> bool:
    """变更订阅。

    Windows 侧没有与 AXObserver 对等的通用通知（UIA 的事件模型还需要额外
    实现），因此目前只有 macOS 支持。
    """
    return MACOS and _has("ApplicationServices")


def can_window_enum() -> bool:
    if MACOS:
        return _has("Quartz")
    if WINDOWS:
        return has_windll()
    return False


def can_uia() -> bool:
    """能不能走 Windows UI Automation 语义通道（对应 macOS 的 AX）。

    只看「实现是否就位」，不看能否连上具体窗口：窗口是否可达取决于它落在
    哪张桌面上（``uia.win`` 会先 ``OpenDesktop`` 拿访问权），那是运行期问题，
    不该让 ``permissions`` 自述成「平台不支持」。
    """
    from .uia import win as uia_win

    return uia_win.available()


# ---------------------------------------------------------------------------
# 断言（带平台化文案）
# ---------------------------------------------------------------------------

#: 各能力在 Windows 上的替代路径。写进 hint 里，调用方一眼知道下一步该做什么。
_WIN_FALLBACK = {
    "ax": "Windows 的语义通道是 UI Automation（UIA）：get_ui_tree 在 can_uia() 为真时"
          "自动返回 channel=uia 的树，无需走 AX；UIA 也不可用时才退到视觉通道"
          "（force_vision=True 看截图、register_points 登记坐标）",
    "screenshot": "Windows 用 DWM 的 PrintWindow 截窗口，无需额外依赖",
    "input": "Windows 用 SendInput 注入，无需额外依赖",
    "observer": "wait_change 目前只在 macOS 上实现；其他平台请直接重试 get_ui_tree，"
                "或用 act(verify=true) 让服务端报告界面是否真的变了",
    "window_enum": "Windows 用 User32 的 EnumWindows 枚举，无需额外依赖",
    "uia": "Windows 的 UIA 通道需要 Windows PowerShell 5.1（系统自带）："
           "确认 %SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe 存在",
}

_MAC_DEPS = {
    "ax": "pip install pyobjc-framework-ApplicationServices",
    "screenshot": "pip install pyobjc-framework-Quartz",
    "input": "pip install pyobjc-framework-Quartz",
    "observer": "pip install pyobjc-framework-ApplicationServices pyobjc-framework-CoreFoundation",
    "window_enum": "pip install pyobjc-framework-Quartz",
    "uia": "UIA 是 Windows 专有通道，macOS 请走 AX（无需额外依赖）",
}

_LABELS = {
    "ax": "辅助功能树（AX）",
    "screenshot": "窗口截图",
    "input": "鼠标/键盘事件注入",
    "observer": "无障碍变更订阅",
    "window_enum": "窗口枚举",
    "uia": "UI Automation 语义通道",
}

#: 能力名 → 探测函数名。存**名字**而不是函数对象：导入时就把对象钉死的话，
#: 任何对 ``can_*`` 的替换（测试、诊断脚本）都会被这层缓存吃掉，
#: 表现为「明明改过了还是按旧结论走」。
_CAPABILITIES = {
    "ax": "can_accessibility",
    "screenshot": "can_screenshot",
    "input": "can_input",
    "observer": "can_observer",
    "window_enum": "can_window_enum",
    "uia": "can_uia",
}


def _available(cap: str) -> bool:
    return bool(globals()[_CAPABILITIES[cap]]())


def _require(cap: str) -> None:
    if _available(cap):
        return
    if WINDOWS:
        hint = _WIN_FALLBACK[cap]
    elif MACOS:
        hint = f"安装依赖后重启进程：{_MAC_DEPS[cap]}"
    else:
        hint = f"当前平台未实现「{_LABELS[cap]}」，仅 macOS 与 Windows 提供实现"
    raise _missing(
        f"当前平台（{sys.platform}）不支持{_LABELS[cap]}", hint
    )


def require_accessibility() -> None:
    _require("ax")


def require_screenshot() -> None:
    _require("screenshot")


def require_input() -> None:
    _require("input")


def require_observer() -> None:
    _require("observer")


def require_window_enum() -> None:
    _require("window_enum")


def require_uia() -> None:
    """要求 UIA 语义通道可用。

    与 ``can_uia()`` 分离的原因和 ``require_*`` 一致：探测只回答「有没有实现」，
    断言才抛 ``PLATFORM_UNSUPPORTED``，让调用方知道重试与换参数都没用。
    """
    _require("uia")


def describe() -> dict:
    """给 ``permissions`` 工具用的自述：这台机器上每块能力是否可用。"""
    return {
        "platform": sys.platform,
        "capabilities": {name: _available(name) for name in _LABELS},
    }
