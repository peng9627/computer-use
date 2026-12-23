"""视觉通道包：截图 + 坐标换算 + 注入。"""

from .capture import Capture, capture_window, project_bounds, verify_scale

__all__ = ["Capture", "capture_window", "verify_scale", "project_bounds"]