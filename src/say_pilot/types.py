"""核心数据类型与错误码。

这一层不依赖任何平台 API，可被所有模块引用，便于离线单测。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal, Protocol


# ---------------------------------------------------------------------------
# 基础几何
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Point:
    x: float
    y: float


@dataclass(frozen=True)
class Size:
    width: float
    height: float


@dataclass(frozen=True)
class Rect:
    """逻辑坐标矩形（非 Retina 物理像素）。

    macOS 多屏环境下 origin 可能为负数，禁止假设 (0, 0) 是主屏左上角。
    """

    x: float
    y: float
    width: float
    height: float

    @property
    def center(self) -> Point:
        return Point(self.x + self.width / 2, self.y + self.height / 2)

    def contains(self, p: Point, margin: float = 0.0) -> bool:
        return (
            self.x - margin <= p.x <= self.x + self.width + margin
            and self.y - margin <= p.y <= self.y + self.height + margin
        )

    def to_dict(self) -> dict[str, float]:
        return {"x": self.x, "y": self.y, "width": self.width, "height": self.height}


# ---------------------------------------------------------------------------
# 通道与元素
# ---------------------------------------------------------------------------

Channel = Literal["ax", "vision", "cdp", "uia"]

#: 走语义动作（不产生系统级输入事件），风险最低。
#: 三个通道共同的语义动作都在这里；只在某一条通道成立的语义动作单独列出，
#: 见 ``UIA_SEMANTIC_ACTIONS``。
SEMANTIC_ACTIONS = ("press", "set_value", "focus", "increment", "decrement")

#: 只有 UIA 通道有语义实现的动作。
#:
#: ``scroll`` 在 Windows 上走 ``ScrollPattern``（跨进程 IPC，不动前台），
#: 但它**不能**进 ``SEMANTIC_ACTIONS``：AX 侧没有等价物（macOS 滚屏只能注入
#: 滚轮事件），放进去会让 macOS 的滚动走一条立刻就失败的语义路径，
#: 而失败后又找不到坐标等价原语，最终把一次本来能工作的滚动变成报错。
UIA_SEMANTIC_ACTIONS = ("scroll",)

#: 必须落到坐标注入或键盘模拟的高风险动作
INJECTION_ACTIONS = (
    "click",
    "right_click",
    "double_click",
    "middle_click",
    "triple_click",
    "scroll",
    "drag",
    "type_text",
    "key_press",
)

Action = Literal[
    "press",
    "set_value",
    "focus",
    "increment",
    "decrement",
    "click",
    "right_click",
    "double_click",
    "middle_click",
    "triple_click",
    "scroll",
    "drag",
    "type_text",
    "key_press",
]


class Role(StrEnum):
    """对外暴露的精简角色集合，AX 与视觉通道共用。"""

    BUTTON = "Button"
    CHECKBOX = "CheckBox"
    RADIO = "RadioButton"
    MENU_ITEM = "MenuItem"
    MENU_BAR_ITEM = "MenuBarItem"
    TEXT_FIELD = "TextField"
    TEXT_AREA = "TextArea"
    LINK = "Link"
    TEXT = "Text"
    ICON = "Icon"
    ROW = "Row"
    CELL = "Cell"
    TAB = "Tab"
    DROP_DOWN = "DropDown"
    SLIDER = "Slider"
    TABLE = "Table"
    WINDOW = "Window"
    WEB_AREA = "WebArea"
    UNKNOWN = "Unknown"


@dataclass
class Target:
    """解析层与执行层之间唯一的契约。

    解析层不关心目标来自 AX、视觉还是 CDP；执行层只对 Target 编程。
    """

    kind: Literal["ax", "coord"]
    element_id: str
    role: Role
    label: str = ""
    bounds: Rect | None = None
    stale: bool = False
    channel: Channel = "ax"
    #: AX 通道下的原始引用；坐标通道下为 None
    native: Any = None
    #: 坐标通道下的置信度（0~1），AX 通道固定为 1.0
    confidence: float = 1.0
    #: 该元素支持的语义动作
    actions: tuple[str, ...] = ()
    #: 仅供执行前核对原生角色、子角色和未折叠的标题，不对外序列化。
    ax_identity: tuple[str, str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "element_id": self.element_id,
            "role": str(self.role),
            "label": self.label,
            "bounds": self.bounds.to_dict() if self.bounds else None,
            "channel": self.channel,
            "stale": self.stale,
            "confidence": self.confidence,
            "actions": list(self.actions),
        }


# ---------------------------------------------------------------------------
# 树节点（对外输出的压缩树）
# ---------------------------------------------------------------------------


@dataclass
class TreeNode:
    element_id: str
    role: Role
    label: str = ""
    value: str | None = None
    enabled: bool = True
    focused: bool = False
    bounds: Rect | None = None
    children: list[TreeNode] = field(default_factory=list)
    #: 上游通道给出的原始角色名（如 AXCell / AXStaticText），
    #: 用于主路径（AX）与其回投影（vision）之间的关联，不对外输出。
    real_role: str = ""
    #: 原始 AXSubrole（如 AXCloseButton / AXIncrementArrow），用于裁剪滚动条等派生控件
    subrole: str = ""
    #: 该元素是否暴露了任意语义动作（AXPress 等）。无名但可动的按钮靠它保留下来
    has_action: bool = False
    #: 密码类控件（UIA ``IsPassword`` / AX ``AXSecureTextField``）。
    #: 为真时 ``value`` 必须为空，且这个空是「不该读」而不是「是空的」——
    #: 两者在输出上不可区分时，模型会反复输入或判定登录失败。
    password: bool = False
    #: 该元素**实测支持**的语义动作（从 AX 动作名 / UIA Pattern 采来，不是按角色猜的）。
    #: 模型据此判断「能 press」还是「只能 click」：猜错就要多付一次降级或一次失败。
    #: 不在这个列表里的动作仍然可能通过坐标注入完成，那是另一条路（要前台）。
    actions: tuple[str, ...] = ()
    #: 采集阶段持有的原始元素引用（AXUIElement / 视觉节点），同样不对外输出
    elements_ref: Any = None
    native_label: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.element_id,
            "role": str(self.role),
            "label": self.label,
        }
        if self.value is not None and not self.password:
            d["value"] = self.value
        if self.password:
            d["password"] = True
        if not self.enabled:
            d["enabled"] = False
        if self.focused:
            d["focused"] = True
        if self.bounds:
            d["bounds"] = self.bounds.to_dict()
        # 只在非空时输出：绝大多数节点是静态文本，空列表纯粹是 token 噪声。
        if self.actions:
            d["actions"] = list(self.actions)
        if self.children:
            d["children"] = [c.to_dict() for c in self.children]
        return d


@dataclass
class TreeSnapshot:
    """一次采集的完整结果。"""

    channel: Channel
    roots: list[TreeNode]
    truncated: bool = False
    #: 截断原因（``max_nodes=3000 已满`` 这类人类可读文本）。
    #: 光给 ``truncated=true`` 时调用方分不清该放宽深度还是节点数，
    #: 两个参数里调错一个就白白重采一次。
    truncated_reason: str | None = None
    node_count: int = 0
    #: 采集耗时（毫秒），便于诊断性能
    elapsed_ms: float = 0.0
    #: 按 pid 采集时 CG 侧报告的窗口在 AX 侧不存在（应用已最小化/无响应）。
    #: 此时退回全应用采集，调用方应提示用户恢复窗口。
    ghost_window: Any = None

    def to_dict(self, *, include_roots: bool = True) -> dict[str, Any]:
        d = {
            "channel": self.channel,
            "truncated": self.truncated,
            "node_count": self.node_count,
            "elapsed_ms": round(self.elapsed_ms, 1),
        }
        if include_roots:
            d["roots"] = [r.to_dict() for r in self.roots]
        if self.truncated and self.truncated_reason:
            d["truncated_reason"] = self.truncated_reason
        if self.ghost_window is not None:
            d["ghost_window"] = {
                "window_id": self.ghost_window.window_id,
                "title": self.ghost_window.title,
            }
        return d


# ---------------------------------------------------------------------------
# 窗口
# ---------------------------------------------------------------------------


@dataclass
class WindowInfo:
    window_id: int
    pid: int
    app: str
    title: str
    bounds: Rect
    layer: int = 0
    on_screen: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "pid": self.pid,
            "app": self.app,
            "title": self.title,
            "bounds": self.bounds.to_dict(),
            "layer": self.layer,
            "on_screen": self.on_screen,
        }


# ---------------------------------------------------------------------------
# 错误码
# ---------------------------------------------------------------------------


class ErrorCode(StrEnum):
    PERMISSION_DENIED = "PERMISSION_DENIED"
    WINDOW_NOT_FOUND = "WINDOW_NOT_FOUND"
    STALE_ELEMENT = "STALE_ELEMENT"
    UNRESOLVABLE = "UNRESOLVABLE"
    ACTION_UNSUPPORTED = "ACTION_UNSUPPORTED"
    RISKY_BLOCKED = "RISKY_BLOCKED"
    OUT_OF_BOUNDS = "OUT_OF_BOUNDS"
    NOT_FRONT_WINDOW = "NOT_FRONT_WINDOW"
    #: quiet 模式下，某动作必须把目标窗口切到前台才能执行，因此被拒绝。
    #: 与 NOT_FRONT_WINDOW 的区别：后者是「调用方需要自己激活窗口后重试」，
    #: 前者是「这个动作在安静模式下根本没有合法实现」，重试也没用。
    NOT_QUIET_CAPABLE = "NOT_QUIET_CAPABLE"
    #: 当前平台根本没有这项能力（不是参数写错、也不是没授权）。
    #: 单独一个错误码是为了让调用方能把「换个参数重试」与「这条路在本机走不通、
    #: 必须改走别的通道」区分开：把所有平台缺失都报成 INTERNAL / PERMISSION_DENIED，
    #: 调用方会去查权限、改坐标，而真正缺的是实现。
    PLATFORM_UNSUPPORTED = "PLATFORM_UNSUPPORTED"
    TIMEOUT = "TIMEOUT"
    #: 用户已经用语音插话打断，旧任务不能继续执行桌面动作。
    VOICE_INTERRUPTED = "VOICE_INTERRUPTED"
    #: 滚动已经到内容边界（顶部/底部）。它不是执行失败，而是「内容就这么多」：
    #: 重试无用，降级成滚轮注入也无用。单列一个码是为了让调用方能把这件事
    #: 当成终态结论，而不是当成一次可重试的失败去反复尝试。
    AT_EDGE = "AT_EDGE"
    INTERNAL = "INTERNAL"


class SayPilotError(Exception):
    def __init__(self, code: ErrorCode, message: str, hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"error": str(self.code), "message": self.message}
        if self.hint:
            d["hint"] = self.hint
        return d


# ---------------------------------------------------------------------------
# 动作结果
# ---------------------------------------------------------------------------


@dataclass
class ActionResult:
    ok: bool
    element_id: str
    action: str
    channel: Channel
    elapsed_ms: float = 0.0
    #: 是否发生过通道降级（AX → 视觉）
    degraded: bool = False
    detail: str = ""
    #: 坐标通道下的实际注入点，便于审计与复盘
    injected_point: Point | None = None
    #: 动作前后界面变化校验结果（仅在 verify=True 时填充）。
    #: None = 没做校验；dict 里 changed=false 且 suspect 存在 = 校验做了但界面没动。
    change: dict[str, Any] | None = None
    #: 动作「已发出但结果未知」（AX 消息超时 / 系统级失败）。
    #: 与 ``ok=False`` 的区别是决定性的：``ok=False`` 表示动作确定没发生，可以安全重试；
    #: ``uncertain=True`` 表示动作**可能已经生效**，重试等于重复提交。
    #: 这类结果 ``ok`` 为 True，因为「有可能成功」不能报成失败——那会直接诱发重试。
    uncertain: bool = False

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "ok": self.ok,
            "element_id": self.element_id,
            "action": self.action,
            "channel": self.channel,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "degraded": self.degraded,
        }
        if self.detail:
            d["detail"] = self.detail
        if self.uncertain:
            d["uncertain"] = True
        if self.injected_point:
            d["injected_point"] = {"x": self.injected_point.x, "y": self.injected_point.y}
        if self.change is not None:
            d["change"] = self.change
        return d


# ---------------------------------------------------------------------------
# 执行器接口
# ---------------------------------------------------------------------------


class Executor(Protocol):
    """执行层契约。新增通道只需实现此协议。"""

    channel: Channel

    def can_handle(self, target: Target, action: str) -> bool: ...

    def execute(self, target: Target, action: str, value: str | None) -> ActionResult: ...
