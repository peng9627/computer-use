"""视觉兜底：把截图交给调用方的多模态模型，由它给出坐标。

为什么是「模型看截图」而不是 OCR：

* OCR 只能给文字，给不出「哪个是按钮、哪个是输入框」，也没法理解纯图标界面
  （工具栏、地图、画布、游戏）。而多模态模型看一张窗口截图，就能直接回答
  "搜索框在 (1203, 186)"。
* 宿主 agent 的模型本身就是多模态的，这一步不需要额外服务、不需要 API key，
  也不会引入新的错误率来源。

因此视觉通道的职责被收敛成两件事：

1. ``screenshot`` / ``get_ui_tree(force_vision=True)`` 返回**真正的图片内容**
   （MCP ``Image``），让模型真的看得到画面，而不是拿到一个本地文件路径。
2. 模型拿回坐标后，用 ``register_points`` 把「逻辑坐标」登记成 ``v*`` 元素，
   后续 ``act`` 与 AX 元素走完全相同的处理流程（含三道安全校验与危险语义拦截）。

坐标注册而不是直接点击，是为了保留可审计性与可重试性：模型说"点 (500, 300)"，
我们记录成一个节点，再由 dispatcher 统一校验前台窗口、边界、危险语义。
"""

from __future__ import annotations

from ..types import ComputerUseError, ErrorCode, Point, Rect, Role

#: 模型给出的坐标被当成「一个点」时的默认包围盒半径（逻辑点）。
#: 25pt ≈ 一颗 44pt 触控目标的四分之一，足够让中心点落在原指位置，
#: 同时不会被 EDGE_MARGIN 误判为越界。
DEFAULT_POINT_RADIUS = 12.0


def clamp_rect_to_window(rect: Rect, window: Rect, radius: float = DEFAULT_POINT_RADIUS) -> Rect:
    """把模型给的框钳制进窗口。

    模型经常给出略微越界的框（尤其是贴着窗口边缘的按钮，或它按"估算"给的坐标）。
    直接拒绝会让调用方反复重试；而放任越界又会在 dispatcher 里炸。
    正确做法是把框收缩到窗口内，并把中心点拉到窗口可视区内部——
    这样点击仍然落在用户看得见的地方，语义等价。
    """
    if rect.width <= 0 or rect.height <= 0:
        rect = Rect(rect.x, rect.y, radius * 2, radius * 2)
    x = max(rect.x, window.x)
    y = max(rect.y, window.y)
    x2 = min(rect.x + rect.width, window.x + window.width)
    y2 = min(rect.y + rect.height, window.y + window.height)
    if x2 <= x or y2 <= y:
        raise ComputerUseError(
            ErrorCode.OUT_OF_BOUNDS,
            f"框 {rect.to_dict()} 完全落在窗口 {window.to_dict()} 之外",
            "坐标必须是全局逻辑坐标（与 list_windows 返回的 bounds 同一坐标系）",
        )
    return Rect(x=x, y=y, width=x2 - x, height=y2 - y)


def point_to_rect(p: Point, radius: float = DEFAULT_POINT_RADIUS) -> Rect:
    return Rect(x=p.x - radius, y=p.y - radius, width=radius * 2, height=radius * 2)


def resolve_box(
    x: float | None,
    y: float | None,
    width: float | None,
    height: float | None,
    radius: float = DEFAULT_POINT_RADIUS,
) -> Rect:
    """把「点或框」统一成 Rect。只给点时按 radius 造一个小框。"""
    if x is None or y is None:
        raise ComputerUseError(
            ErrorCode.UNRESOLVABLE, "必须给出 x / y 坐标", "坐标为全局逻辑坐标"
        )
    if width is None or height is None or width <= 0 or height <= 0:
        return point_to_rect(Point(float(x), float(y)), radius)
    return Rect(x=float(x), y=float(y), width=float(width), height=float(height))


def as_target_spec(
    role: str | None, label: str, bounds: Rect, confidence: float = 0.5
) -> tuple[str, Role, str, Rect, float]:
    """构造 resolver.register_coord 需要的元素元组。

    role 让模型自己报（button / textfield / icon / text / unknown），
    但不能盲信：非法值一律退化成 Role.UNKNOWN，避免污染 RISKY 判定与降级逻辑。
    """
    r = _coerce_role(role)
    return ("", r, label or "", bounds, max(0.0, min(1.0, confidence)))


_ROLE_WORDS = {
    "button": Role.BUTTON,
    "btn": Role.BUTTON,
    "checkbox": Role.CHECKBOX,
    "radio": Role.RADIO,
    "textfield": Role.TEXT_FIELD,
    "text_field": Role.TEXT_FIELD,
    "input": Role.TEXT_FIELD,
    "textarea": Role.TEXT_AREA,
    "text_area": Role.TEXT_AREA,
    "text": Role.TEXT,
    "label": Role.TEXT,
    "icon": Role.ICON,
    "image": Role.ICON,
    "link": Role.LINK,
    "tab": Role.TAB,
    "dropdown": Role.DROP_DOWN,
    "select": Role.DROP_DOWN,
    "row": Role.ROW,
    "cell": Role.CELL,
    "menu": Role.MENU_ITEM,
    "menuitem": Role.MENU_ITEM,
    "window": Role.WINDOW,
}


def _coerce_role(raw: str | None) -> Role:
    if not raw:
        return Role.UNKNOWN
    key = str(raw).strip().lower().replace(" ", "").replace("-", "_")
    for r in Role:
        if key == r.value.lower():
            return r
    return _ROLE_WORDS.get(key, Role.UNKNOWN)
