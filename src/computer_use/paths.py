"""跨平台的默认目录。

为什么单独一层：过去默认目录直接写成 ``~/.cache/computer-use``。
``~/.cache`` 是 XDG 惯例，Windows 上它会硬生生在用户目录里造一个隐藏的
``.cache`` 文件夹，既不符合系统惯例，也会被各种清理工具当成垃圾。
按平台挑一个符合各自惯例的位置，调用方不必关心。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

#: 环境变量覆盖缓存根目录（审计、截图、规则配置都在它下面）。
ENV_HOME = "COMPUTER_USE_HOME"


def _default_home() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "computer-use"
        return Path.home() / "AppData" / "Local" / "computer-use"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "computer-use"
    base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "computer-use"


def home() -> Path:
    """缓存根目录。每次调用重新读环境变量，便于测试与多实例隔离。"""
    custom = os.environ.get(ENV_HOME)
    return Path(custom).expanduser() if custom else _default_home()
