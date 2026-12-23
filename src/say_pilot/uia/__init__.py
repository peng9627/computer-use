"""Windows UI Automation 通道。

macOS 的语义通道是 Accessibility（``ax`` 包）；Windows 上对应的是 UI
Automation。两者的能力边界相似：按标识定位控件、走 IPC 触发，不依赖
坐标注入，也不要求目标窗口在前台。
"""

from . import win

__all__ = ["win"]
