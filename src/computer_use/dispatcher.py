"""通道选择、安全校验与降级。

调用方只调 act()，不关心底层走 AX 还是坐标注入。
降级是能力降级，不是流程分叉。
"""

from __future__ import annotations

import time

from . import windows as win_mod
from .types import (
    Action,
    ActionResult,
    ComputerUseError,
    ErrorCode,
    INJECTION_ACTIONS,
    Point,
    Role,
    SEMANTIC_ACTIONS,
    Target,
)

#: 含危险语义的动作词。兜底路径（坐标注入）默认拒绝，
#: 需调用方显式 allow_risky=True。
RISKY_KEYWORDS = (
    "delete", "remove", "trash", "erase", "reset",
    "submit", "confirm", "send", "pay", "buy", "purchase",
    "删除", "移除", "清空", "重置", "提交", "确认", "支付", "发送",
)

#: 坐标注入前要求目标窗口是前台窗口（避免事件落到别的应用）
REQUIRE_FRONT_FOR_INJECTION = True

#: 目标点与窗口边距。太靠近边缘容易点到窗口外。
EDGE_MARGIN = 2.0

#: 语义动作在坐标通道上的等价原语。
#: 语义动作（AX 内部实现）失败时不可能"原样重放"到坐标层，
#: 必须显式规定它退化成什么，否则会抛"坐标通道不支持 press"这种内部错误。
#: 注意 set_value 不在这里：粘贴文本不等于赋值，调用方该用 type_text。
COORD_FALLBACK: dict[str, str] = {
    "press": "click",
    "focus": "activate",
}


def is_risky(target: Target) -> bool:
    text = f"{target.label}".lower()
    return any(k in text for k in RISKY_KEYWORDS)


class Dispatcher:
    def __init__(self, resolver) -> None:
        self.resolver = resolver

    # ------------------------------------------------------------------

    def act(
        self,
        pid: int,
        window_id: int | None,
        element_id: str,
        action: Action,
        value: str | None = None,
        allow_risky: bool = False,
    ) -> ActionResult:
        target = self.resolver.resolve(pid, window_id, element_id)
        return self.dispatch(target, pid, window_id, action, value, allow_risky)

    def dispatch(
        self,
        target: Target,
        pid: int,
        window_id: int | None,
        action: Action,
        value: str | None = None,
        allow_risky: bool = False,
    ) -> ActionResult:
        started = time.perf_counter()
        degraded_from_ax = False

        # 1) 语义动作优先走 AX
        if action in SEMANTIC_ACTIONS and target.kind == "ax":
            res = self._try_ax(target, action, value)
            if res.ok:
                return res
            # AX 失败 → 投影成坐标目标降级
            target = self._degrade_to_coord(target)
            if target is None:
                raise ComputerUseError(
                    ErrorCode.ACTION_UNSUPPORTED,
                    f"AX 动作 {action} 失败，且元素无可用边界无法降级",
                    "检查元素是否可见，或重新获取树",
                )
            # 语义动作在坐标通道没有对应实现，必须投影成等价的原语动作：
            # press → click（点中心），focus → activate（AXRaise，不产生输入事件）
            if action not in COORD_FALLBACK:
                raise ComputerUseError(
                    ErrorCode.ACTION_UNSUPPORTED,
                    f"AX 动作 {action} 失败，且该动作在坐标通道没有等价实现",
                    "set_value 请改用 type_text；increment/decrement 请改用 key_press",
                )
            action = COORD_FALLBACK[action]
            degraded_from_ax = True

        # 2) 坐标通道
        if target.kind == "coord":
            res = self._coord(target, pid, window_id, action, value, allow_risky, started)
            # 降级标记必须打在最终结果上：坐标层返回的是全新 ActionResult，
            # 之前打在 AX 中间结果上的 degraded 到这里就丢了。
            res.degraded = degraded_from_ax
            return res

        raise ComputerUseError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"动作 {action} 与通道 {target.channel} 不匹配",
        )

    # ------------------------------------------------------------------

    def _try_ax(self, target: Target, action: str, value: str | None) -> ActionResult:
        from .ax import actions as ax_actions

        return ax_actions.execute(target, action, value)

    def _degrade_to_coord(self, target: Target) -> Target | None:
        if target.bounds is None or target.bounds.width <= 0 or target.bounds.height <= 0:
            return None
        return Target(
            kind="coord",
            element_id=target.element_id,
            role=target.role,
            label=target.label,
            bounds=target.bounds,
            channel="vision",
            confidence=0.6,  # 由 AX 边界推导的中心点，置信度低于视觉识别结果
            native=target.native,  # activate 等价实现需要原始 AX 元素
        )

    def _coord(
        self,
        target: Target,
        pid: int,
        window_id: int | None,
        action: str,
        value: str | None,
        allow_risky: bool,
        started: float,
    ) -> ActionResult:
        from .vision import coords

        # 安全校验一：危险语义默认拒绝
        if is_risky(target) and not allow_risky:
            raise ComputerUseError(
                ErrorCode.RISKY_BLOCKED,
                f"元素「{target.label}」含危险语义，坐标注入路径默认拒绝",
                "确认无误后传 allow_risky=true",
            )

        # 不产生输入事件的动作（键盘模拟 / AXRaise 置焦）不需要坐标校验，
        # 但同样要求目标窗口在前台。
        if action in ("type_text", "key_press", "activate"):
            if window_id is not None:
                self._assert_front(window_id)
            res = coords.execute(target, action, value, Point(0, 0))
            res.elapsed_ms = (time.perf_counter() - started) * 1000
            return res

        if action != "click":
            raise ComputerUseError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"坐标通道不支持动作 {action}",
                "可用的坐标动作：click / activate / type_text / key_press",
            )

        if target.bounds is None:
            raise ComputerUseError(
                ErrorCode.UNRESOLVABLE, f"元素 {target.element_id} 没有可用坐标"
            )

        # 安全校验二：注入前实时重新读取窗口边界（防止截图后窗口移位）
        if window_id is None:
            raise ComputerUseError(
                ErrorCode.UNRESOLVABLE, "坐标注入必须指定 window_id"
            )
        win = win_mod.get_window(window_id)
        point = target.bounds.center

        if not win.bounds.contains(point, margin=EDGE_MARGIN):
            hint = "窗口可能被移动或缩放，请重新获取树/截图"
            if target.role in (Role.TEXT_AREA, Role.TEXT_FIELD):
                # 文本区的 AX 边界是**整个可滚动文档**（实测文本编辑：y=-156 高 3666，
                # 远超 418pt 的窗口），中心点落在窗口外是常态。这是语义降级不可用，
                # 不是窗口移位，必须给出正确指引，否则调用方会反复重取树。
                hint = (
                    "文本编辑类元素的 AX 边界覆盖整个文档而非可视区，"
                    "点击其中心点必然越界。请改用 focus（可聚焦）或 type_text（剪贴板粘贴），"
                    "它们的坐标会钳制到窗口内"
                )
            raise ComputerUseError(
                ErrorCode.OUT_OF_BOUNDS,
                f"目标点 ({point.x:.1f}, {point.y:.1f}) 已偏出窗口 {window_id}",
                hint,
            )

        # 安全校验三：目标窗口必须是前台窗口
        self._assert_front(window_id)

        res = coords.execute(target, action, value, point)
        res.elapsed_ms = (time.perf_counter() - started) * 1000
        return res

    def _assert_front(self, window_id: int) -> None:
        if not REQUIRE_FRONT_FOR_INJECTION:
            return
        if not win_mod.is_front_window(window_id):
            raise ComputerUseError(
                ErrorCode.NOT_FRONT_WINDOW,
                f"窗口 {window_id} 不是前台窗口，注入事件可能落到其他应用",
                "先激活目标窗口（用 press 点击其标题栏或调用 activate）",
            )