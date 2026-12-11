"""MCP 工具面。

工具集刻意保持精简：list_windows / get_ui_tree / act / screenshot / permissions。
复杂能力通过参数暴露，而不是堆工具数量。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import permissions, windows as win_mod
from .dispatcher import Dispatcher
from .resolver import Resolver, refresh_ax
from .types import Action, ComputerUseError, ErrorCode
from .vision import capture as vision_capture

_DEFAULT_OUT_DIR = Path.home() / ".cache" / "computer-use" / "shots"


class ComputerUse:
    """MCP 工具的宿主对象，持有 resolver 与 dispatcher 状态。"""

    def __init__(self, screenshot_dir: Path | None = None) -> None:
        self.resolver = Resolver()
        self.dispatcher = Dispatcher(self.resolver)
        self.screenshot_dir = screenshot_dir or _DEFAULT_OUT_DIR
        #: element_id → (pid, window_id)。多窗口应用必须精确绑定窗口：
        #: 同一个 e3 在访达的「下载」窗口和「简介」窗口里指两个不同元素。
        self._id_scope: dict[str, tuple[int, int | None]] = {}

    def _bind(self, scope: tuple[int, int | None], snap) -> None:
        """把本次采集产生的 element_id 绑定到作用域，供 act 反查 pid/window。"""
        def walk(nodes) -> None:
            for n in nodes:
                self._id_scope[n.element_id] = scope
                walk(n.children)

        walk(snap.roots)

    def _infer_scope(self, pid: int, window_id: int | None) -> tuple[int, int | None]:
        """按窗口采集时，同一应用的其他窗口不应互相看到对方的 ID。

        如果调用方只给了 window_id（常见情形），pid 从窗口反查即可；
        只给了 pid 时沿用全树作用域，并附上 guidance 提示。
        """
        return (pid, window_id)

    # -- 只读 ---------------------------------------------------------------

    def permissions(self) -> dict[str, Any]:
        state = permissions.inspect()
        return {**state.to_dict(), "ok": state.ok}

    def list_windows(self, include_offscreen: bool = False) -> list[dict[str, Any]]:
        return [w.to_dict() for w in win_mod.list_windows(include_offscreen)]

    def get_ui_tree(
        self,
        pid: int | None = None,
        window_id: int | None = None,
        force_vision: bool = False,
    ) -> dict[str, Any]:
        """采集压缩树。

        走 AX 主路径；树为空或过瘦（无权限 / 未暴露）时返回空树并标注原因，
        视觉节点化由调用方决定是否触发（避免每次操作都截图）。
        """
        adopt = False
        if pid is None:
            if window_id is None:
                raise ComputerUseError(
                    ErrorCode.UNRESOLVABLE, "pid 与 window_id 至少提供一个"
                )
            pid = win_mod.get_window(window_id).pid
        elif window_id is None:
            # 只给 pid：先收敛到该应用最靠前的窗口，再走按窗口采集的
            # 快路径（只给 pid 的全量采集会把菜单栏和所有窗口都拉一遍，
            # 实测活动监视器要 43s，按窗口只要百毫秒级）。
            win = win_mod.frontmost_window_of_pid(pid)
            if win is None:
                raise ComputerUseError(
                    ErrorCode.WINDOW_NOT_FOUND,
                    f"进程 {pid} 没有可用的可见窗口",
                    "应用可能已最小化；恢复后重新 list_windows，或直接传 window_id",
                )
            window_id, adopt = win.window_id, True

        if force_vision:
            return self._vision_tree(pid, window_id)

        permissions.require_accessibility()
        scope = self._infer_scope(pid, window_id)
        snap = refresh_ax(self.resolver, pid, window_id, adopt_window=adopt)
        self._bind(scope, snap)
        result = snap.to_dict()
        result["window_id"] = window_id

        from .ax.provider import is_empty_tree, is_too_sparse

        if is_empty_tree(snap):
            result["guidance"] = (
                "AX 树为空。可能是应用未暴露无障碍树，或缺少辅助功能权限。"
                "可改用 screenshot + 视觉定位。"
            )
        elif is_too_sparse(snap):
            result["guidance"] = "AX 树节点过少，建议结合 screenshot 视觉兜底。"
        if snap.ghost_window is not None:
            result["guidance"] = (
                f"窗口 {window_id} 在 AX 侧不存在（应用可能已最小化），"
                "已退回全应用采集，结果含菜单栏等非窗口内容。请恢复窗口后重试。"
            )
        return result

    def _vision_tree(self, pid: int, window_id: int | None) -> dict[str, Any]:
        """视觉节点化占位实现。

        真正的 OCR / 分割在此接入（优先用 Vision framework 的
        VNRecognizeTextRequest），产出的框按 project_bounds 换算成逻辑坐标，
        再注册进 resolver 分配 e 编号，与 AX 树共用输出格式。
        """
        if window_id is None:
            raise ComputerUseError(ErrorCode.UNRESOLVABLE, "视觉树需要 window_id")
        cap = vision_capture.capture_window(window_id, self.screenshot_dir)
        ok, note = vision_capture.verify_scale(cap)
        return {
            "channel": "vision",
            "window_id": window_id,
            "pid": pid,
            "capture": cap.to_dict(),
            "scale_check": {"ok": ok, "note": note},
            "roots": [],
            "guidance": "视觉节点化尚未实现，当前仅返回截图与坐标上下文。",
        }

    def screenshot(self, window_id: int, fmt: str = "png") -> dict[str, Any]:
        cap = vision_capture.capture_window(window_id, self.screenshot_dir, fmt)
        ok, note = vision_capture.verify_scale(cap)
        return {**cap.to_dict(), "scale_check": {"ok": ok, "note": note}}

    # -- 写入 ---------------------------------------------------------------

    def act(
        self,
        element_id: str,
        action: Action,
        pid: int | None = None,
        window_id: int | None = None,
        value: str | None = None,
        allow_risky: bool = False,
    ) -> dict[str, Any]:
        # element_id 优先于调用方给出的 pid/window：ID 是采集时分配的，
        # 天然绑定到当时的窗口，跨窗口误用应直接在这里纠正而不是解析到别的元素。
        bound = self._id_scope.get(element_id)
        if bound is not None:
            pid, window_id = bound
        elif pid is None:
            if window_id is None:
                raise ComputerUseError(
                    ErrorCode.UNRESOLVABLE, "pid 与 window_id 至少提供一个"
                )
            pid = win_mod.get_window(window_id).pid

        return self.dispatcher.act(
            pid=pid,
            window_id=window_id,
            element_id=element_id,
            action=action,
            value=value,
            allow_risky=allow_risky,
        ).to_dict()


# ---------------------------------------------------------------------------
# MCP server 入口
# ---------------------------------------------------------------------------


def build_server():  # pragma: no cover - 需要 mcp 依赖
    from mcp.server.mcpserver import MCPServer

    app = MCPServer(
        name="computer-use",
        title="macOS 桌面自动化",
        instructions=(
            "以 Accessibility 树为主路径操作 macOS 界面。"
            "先调用 list_windows 找到目标窗口，再 get_ui_tree 拿带 e 编号的节点树，"
            "最后用 act 按 element_id 执行动作。元素 ID 有 30 秒有效期，过期需重新取树。"
        ),
    )
    cu = ComputerUse()

    def wrap(fn):
        """统一错误转换：把 ComputerUseError 转成可读文本返回给模型。"""
        def inner(*a, **kw):
            try:
                return fn(*a, **kw)
            except ComputerUseError as e:
                return {"error": str(e.code), "message": e.message, "hint": e.hint}
        return inner

    @app.tool()
    def permissions() -> dict:
        """检查辅助功能与屏幕录制权限是否已授予。"""
        return cu.permissions()

    @app.tool()
    def list_windows(include_offscreen: bool = False) -> list:
        """列出可操作的窗口（窗口 ID、进程、应用名、标题、逻辑坐标边界）。"""
        return cu.list_windows(include_offscreen)

    @app.tool()
    def get_ui_tree(pid: int | None = None, window_id: int | None = None,
                    force_vision: bool = False) -> dict:
        """采集窗口的压缩无障碍树，返回带 e 编号的节点。超过 30s 需重新获取。

        只传 pid 时会自动定位该应用最靠前的窗口；想指定窗口请传 window_id。
        """
        return wrap(cu.get_ui_tree)(pid, window_id, force_vision)

    @app.tool()
    def act(element_id: str, action: str, pid: int | None = None,
            window_id: int | None = None, value: str | None = None,
            allow_risky: bool = False) -> dict:
        """对元素执行动作。action 取值：press/set_value/focus/increment/decrement/click/type_text/key_press。"""
        return wrap(cu.act)(element_id, action, pid, window_id, value, allow_risky)

    @app.tool()
    def screenshot(window_id: int, fmt: str = "png") -> dict:
        """截取单个窗口，返回文件路径、逻辑边界与像素缩放比。"""
        return wrap(cu.screenshot)(window_id, fmt)

    return app


def main() -> None:  # pragma: no cover
    build_server().run()


if __name__ == "__main__":  # pragma: no cover
    main()