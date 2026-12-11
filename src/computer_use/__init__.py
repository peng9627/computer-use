"""computer-use：macOS 桌面自动化 MCP Server。

以 Accessibility 树为主路径，视觉截图 + 坐标注入为兜底。
"""

from .types import (
    ActionResult,
    ComputerUseError,
    ErrorCode,
    Point,
    Rect,
    Role,
    Size,
    Target,
    TreeNode,
    TreeSnapshot,
    WindowInfo,
)

__version__ = "0.1.0"

__all__ = [
    "ActionResult",
    "ComputerUseError",
    "ErrorCode",
    "Point",
    "Rect",
    "Role",
    "Size",
    "Target",
    "TreeNode",
    "TreeSnapshot",
    "WindowInfo",
    "__version__",
]