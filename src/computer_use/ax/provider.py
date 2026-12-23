"""AX 树采集与裁剪。

AX 树相当于原生应用的 DOM：按角色/标题/标识定位，不依赖像素。
浏览器网页内容在此处表现为单个 AXWebArea，内部不展开，交由 CDP 通道。
"""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import Any

from .. import platform as plat
from ..types import (
    ComputerUseError,
    ErrorCode,
    Rect,
    Role,
    Target,
    TreeSnapshot,
    TreeNode,
    WindowInfo,
)

# 深度与节点上限。树过大会拖垮 IPC，必须提前截断。
MAX_DEPTH = 40
MAX_NODES = 3000

#: 对外输出的角色白名单。AXGroup / AXLayoutArea 等透明容器不输出，
#: 但其子节点会被提升到上层。
#: 注意顺序：AXMenuBarItem 必须排在 AXMenuItem 之前；
#: 旧式精确匹配不受影响，但后续若要加前缀匹配（AXMenuItem*），顺序就决定正确性。
ROLE_RULES: tuple[tuple[str, Role], ...] = (
    ("AXButton", Role.BUTTON),
    ("AXCheckBox", Role.CHECKBOX),
    ("AXRadioButton", Role.RADIO),
    ("AXMenuBarItem", Role.MENU_BAR_ITEM),
    ("AXMenuItem", Role.MENU_ITEM),
    ("AXTextField", Role.TEXT_FIELD),
    ("AXSecureTextField", Role.TEXT_FIELD),  # 密码框：角色同输入框，但值必须脱敏
    ("AXTextArea", Role.TEXT_AREA),
    ("AXLink", Role.LINK),
    ("AXStaticText", Role.TEXT),
    ("AXRow", Role.ROW),
    ("AXCell", Role.CELL),
    ("AXTab", Role.TAB),
    ("AXPopUpButton", Role.DROP_DOWN),
    ("AXSlider", Role.SLIDER),
    ("AXTable", Role.TABLE),
    ("AXOutline", Role.TABLE),
    ("AXWindow", Role.WINDOW),
    ("AXWebArea", Role.WEB_AREA),
)

#: macOS 13+ 的扁平化/新角色名，以及部分应用（Electron / SwiftUI）上报的变体。
#: 不做别名会让这些节点全部退化成 Unknown，浪费白名单。
ROLE_ALIASES: dict[str, Role] = {
    "AXHeading": Role.TEXT,
    "AXImage": Role.ICON,
    "AXLabel": Role.TEXT,
    "AXToggle": Role.CHECKBOX,
    "AXCheckBox": Role.CHECKBOX,  # 新版统一为 AXCheckBox，AXSwitch 已废弃
    "AXSearchField": Role.TEXT_FIELD,
    "AXComboBox": Role.DROP_DOWN,
    "AXGrid": Role.TABLE,
    "AXList": Role.TABLE,
}

ROLE_MAP: dict[str, Role] = {**dict(ROLE_RULES), **ROLE_ALIASES}

#: 密码/安全输入框。它们的 AXValue 是**用户输入的真实字符**（不是圆点），
#: 直接写进树里就等于把密码落进模型上下文与日志。必须整类脱敏：
#: 保留元素（否则无法 focus / 输入），但值永不输出。
_SECURE_ROLES = {"AXSecureTextField"}

#: 这些角色自身无信息量，只保留其子树
TRANSPARENT_ROLES = {
    "AXGroup",
    "AXLayoutArea",
    "AXLayoutItem",
    "AXUnknown",
    "AXSplitGroup",
    "AXScrollArea",
    "AXGenericElement",
}

# 常用 AX 属性名（避免各处硬编码字符串拼错）
A_ROLE = "AXRole"
A_SUBROLE = "AXSubrole"
A_TITLE = "AXTitle"
A_DESC = "AXDescription"
A_ID = "AXIdentifier"
A_VALUE = "AXValue"
A_ENABLED = "AXEnabled"
A_FOCUSED = "AXFocused"
A_POSITION = "AXPosition"
A_SIZE = "AXSize"
A_CHILDREN = "AXChildren"
A_ACTIONS = "AXActions"  # 应用级属性；元素级请用 AXUIElementCopyActionNames
A_MENU_BAR = "AXMenuBar"
A_EXTRAS_MENU_BAR = "AXExtrasMenuBar"
A_WINDOWS = "AXWindows"


def _AS():
    from .. import platform as plat

    # 能力判定在 import 之前：Windows 上没有 ApplicationServices 这个包，
    # 按「缺依赖」报会让调用方去 pip install pyobjc——装完依然没有 AX 树。
    plat.require_accessibility()
    import ApplicationServices as AS

    return AS


def get_attr(el, attr: str) -> Any:
    """读取失败返回 None。属性不存在是常态，不应抛异常。

    单次 IPC 在本机访达上实测约 8ms（跨进程往返），因此调用方应该
    用 _Builder._a 做缓存，不要对同一元素重复读取。
    """
    AS = _AS()
    try:
        err, val = AS.AXUIElementCopyAttributeValue(el, attr, None)
    except Exception:
        return None
    return val if _ax_ok(err) else None


def _ax_ok(code) -> bool:
    try:
        return int(code) == 0
    except Exception:
        return False


#: ``build_full`` 对每个元素都要读的属性集合。顺序无关，但必须只在这里定义：
#: 批量读的收益全部来自「一次 IPC 拿完」，分散着写会退回逐属性往返。
_BULK_ATTRS: tuple[str, ...] = (
    A_ROLE,
    A_SUBROLE,
    A_TITLE,
    A_DESC,
    A_VALUE,
    A_ENABLED,
    A_FOCUSED,
    A_POSITION,
    A_SIZE,
    A_CHILDREN,
)


def get_attrs(el, attrs: tuple[str, ...] | list[str]) -> dict[str, Any] | None:
    """一次 IPC 读多个属性，返回 ``{属性名: 值}``。

    返回 ``None`` 表示批量通道不可用（老系统、非 AXUIElement、权限缺失），
    调用方应退回 ``get_attr`` 逐属性读，而不是把失败当成「属性都是空」。

    两个必须归一的地方：

    * **不存在的属性不是 ``None``，而是一个包着 AXError 的 ``AXValue``**
      （实测 -25205 无法识别 / -25212 属性不支持）。不拆开会被当成真实值，
      进而让 ``str(v)`` 产出 ``<AXValue 0x...> {value = error:...}`` 这种垃圾串。
    * 返回值个数可能与入参不等。数量对不上就整批作废，逐属性重读 ——
      错位的字典比慢更糟。

    实测同一批属性（10 个）在本机：逐属性 0.83ms/元素，批量 0.24ms/元素。
    """
    try:
        AS = _AS()
        names = list(attrs)
        err, vals = AS.AXUIElementCopyMultipleAttributeValues(el, names, 0, None)
    except Exception:
        return None
    if not _ax_ok(err) or vals is None or len(vals) != len(names):
        return None

    out: dict[str, Any] = {}
    for attr, val in zip(names, vals):
        if val is not None:
            try:
                if AS.AXValueGetValue(val, AS.kAXValueAXErrorType, None)[0]:
                    val = None
            except Exception:
                pass  # 不是 AXValue（字符串/布尔/数组）就是真值
        out[attr] = val
    return out


def _decode_bounds(pos, size) -> Rect | None:
    if pos is None or size is None:
        return None
    AS = _AS()
    try:
        ok_p, pt = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
        ok_s, sz = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
    except Exception:
        return None
    if not (ok_p and ok_s):
        return None
    return Rect(x=float(pt.x), y=float(pt.y), width=float(sz.width), height=float(sz.height))


def validate_target(target: Target) -> None:
    """操作前只回读目标控件，发现变动就拒绝沿用旧坐标或语义引用。"""
    attrs = (A_ROLE, A_SUBROLE, A_TITLE, A_DESC, A_ENABLED, A_POSITION, A_SIZE)
    current = get_attrs(target.native, attrs)
    if current is None:
        current = {name: get_attr(target.native, name) for name in attrs}
    identity = (
        str(current.get(A_ROLE) or ""),
        str(current.get(A_SUBROLE) or ""),
        str(current.get(A_TITLE) or current.get(A_DESC) or ""),
    )
    enabled = current.get(A_ENABLED)
    if (identity != target.ax_identity or (enabled is not None and not enabled)
            or (target.bounds is not None
                and _decode_bounds(current.get(A_POSITION), current.get(A_SIZE)) != target.bounds)):
        raise ComputerUseError(
            ErrorCode.STALE_ELEMENT,
            f"控件 {target.element_id} 已变化、禁用或不可读",
            "用 get_ui_tree(refresh=true) 重新定位",
        )


def get_bounds(el) -> Rect | None:
    """AXPosition/AXSize 是 AXValue 包装，必须解包成 CGPoint/CGSize。"""
    plat.require_accessibility()
    return _decode_bounds(get_attr(el, A_POSITION), get_attr(el, A_SIZE))


def _label(el, want_value: bool = True) -> tuple[str, str | None]:
    """返回 (label, value)。label 取 title，回退 description。

    `want_value=False` 时完全不读 AXValue：纯文本叶子、无子节点的
    装饰性图标都拿不到 value，省一次 IPC。
    """
    title = get_attr(el, A_TITLE)
    label = str(title) if title else ""
    if not label:
        desc = get_attr(el, A_DESC)
        label = str(desc) if desc else ""

    val: str | None = None
    if want_value:
        value = get_attr(el, A_VALUE)
        if isinstance(value, (str, int, float)):
            val = str(value)
    return label, val


#: 这些角色永远不会被点击/置焦，enabled 不需要惰读
_STATIC_ROLES = {Role.TEXT, Role.ICON, Role.WINDOW, Role.TABLE, Role.WEB_AREA}

#: 不需要为「是否有动作」付 IPC 的角色：纯文本/图标/窗口/表格容器。
#: 其余角色在 build_full 阶段查一次动作列表（实测单个元素约 0.1ms）。
_NO_ACTION_PROBE_ROLES = _STATIC_ROLES | {Role.ROW, Role.CELL}

#: AX 动作名 → 本工具的动作名。只映射对外真正支持的那几个：
#: 把 ``AXOpen`` / ``AXShowMenu`` 也报出去等于承诺了做不到的事。
_ACTION_NAME_MAP: dict[str, str] = {
    "AXPress": "press",
    "AXConfirm": "press",
    "AXIncrement": "increment",
    "AXDecrement": "decrement",
    "AXShowMenu": "press",
}


def _supported_actions(names: Iterable[str]) -> tuple[str, ...]:
    """把 AX 原始动作名收敛成对外动作名（保序去重）。

    为什么不直接透出 ``AXPress``：模型看得懂 ``press``，看不懂 AX 常量；
    而且对外承诺的必须是 ``act`` 真能执行的动作名，否则它照着树发请求会失败。
    """
    out: list[str] = []
    for raw in names:
        mapped = _ACTION_NAME_MAP.get(str(raw))
        if mapped and mapped not in out:
            out.append(mapped)
    return tuple(out)


#: 只有文本类控件值得再付一次 ``AXUIElementIsAttributeSettable``：
#: ``set_value`` 不是 AX 动作名，光看 action 列表永远报不出来，模型就会
#: 放弃赋值、改走「focus + 按键」，而按键要求前台且会被落点校验拦住。
#: 按钮/复选框的 AXValue 不是可写文本，探它们只是白花 IPC。
_SET_VALUE_PROBE_ROLES = {Role.TEXT_FIELD, Role.TEXT_AREA, Role.DROP_DOWN}


def value_settable(el) -> bool:
    """该元素的 ``AXValue`` 是否可写（= ``set_value`` 能不能成）。"""
    try:
        # ``_AS()`` 自身在非 macOS 上就抛 PLATFORM_UNSUPPORTED：能力探测
        # 不能把整次采集带崩，只能静默当成「不可写」。
        AS = _AS()
        err, settable = AS.AXUIElementIsAttributeSettable(el, A_VALUE, None)
    except Exception:
        return False
    return err == 0 and bool(settable)

#: 有交互语义的角色。只有它们才值得为"无名"节点去探子节点的文本
#: （标题栏的关闭/最小化/全屏按钮实测没有任何 title/description）。
_INTERACTIVE_ROLES = {
    Role.BUTTON,
    Role.CHECKBOX,
    Role.RADIO,
    Role.MENU_ITEM,
    Role.MENU_BAR_ITEM,
    Role.LINK,
    Role.TAB,
    Role.DROP_DOWN,
    Role.SLIDER,
}

#: 滚动条及其按钮/指示器。它们既没有可用名字，也不该交给模型去点
#: （滚动请用 AXScrollUpByPage 之类的语义动作），实测一台 2 窗口的访达
#: 能贡献 50+ 个这样的节点。
_SCROLL_ROLES = {"AXScrollBar", "AXValueIndicator", "AXSplitter", "AXGrowArea"}

#: 采集阶段就**不展开子树**的角色：它们在 ``select()`` 里要么整棵丢弃
#: （滚动条族），要么只留一个占位节点（网页区域交给 CDP 通道）。
#: 既然结论与子树内容无关，就不该把子树爬完再扔 —— 实测 Chrome 单窗口
#: 网页区域含 5572 个元素（2985 AXGroup + 2407 AXStaticText），全爬 4.2s，
#: 最终只输出 1 个 ``web content (use CDP)`` 节点。提前停爬后同一窗口 47ms，
#: 输出逐字段一致。
_STOP_SUBTREE_ROLES = {"AXWebArea", *_SCROLL_ROLES}
_SCROLL_BUTTON_SUBROLES = {
    "AXIncrementArrow",
    "AXDecrementArrow",
    "AXIncrementPage",
    "AXDecrementPage",
}


def _read_flag(el, attr: str, default: bool) -> bool:
    v = get_attr(el, attr)
    return default if v is None else bool(v)


def _ax_role(el) -> str:
    r = get_attr(el, A_ROLE)
    return str(r) if r else ""


def _is_menu_bar(el, menu_bar) -> bool:
    """判断 el 是否为应用根节点的菜单栏。

    AXMenuBar 在应用根节点的 AXChildren 里和窗口并列出现（真实数据确认），
    展开后动辄 200+ 个 MenuItem，会淹没真正的 UI。
    这里用根节点的 AXMenuBar 属性做比对，而不是靠角色推测。

    注意：每次读取属性都会重新构造 pyobjc 包装对象，所以必须用 `==`
    （背后是 CFEqual）而不是 `is`。
    """
    if menu_bar is None:
        return False
    try:
        return bool(el == menu_bar)
    except Exception:
        return False


def _element_key(el):
    """元素身份键，用于去重与属性缓存。

    pyobjc 的包装对象每次读属性都会重新构造，``id()`` 不稳定：
    实测同一底层元素两次读到的 ``id()`` 相差 4GB 以上，用它做键时
    ``_children_idx`` 的跨父去重等于没有；更糟的是包装对象被回收后
    地址会被新对象复用，``id()`` 可能**错误命中**另一个元素的缓存。

    而 ``AXUIElement`` 的 ``hash()`` 走 CFHash、``==`` 走 CFEqual，
    跨包装对象仍然相等。所以直接拿元素本身做 dict 键：dict 会先用
    hash 定位、再用 ``==`` 确认，碰撞时不会把两个不同元素误合并。

    代价实测 6.3us / 次（对象键查表），远低于一次 AX IPC（0.1~8ms）。
    不可 hash 的包装（极旧的 pyobjc）退回 ``id()``，此时行为与旧版一致，
    不会比现在更差。
    """
    try:
        hash(el)
    except TypeError:
        return ("id", id(el))
    return el


class _Builder:
    """递归采集。负责深度/节点上限与裁剪规则。"""

    def __init__(
        self,
        menu_bar=None,
        max_depth: int = MAX_DEPTH,
        max_nodes: int = MAX_NODES,
        text_limit: int | None = None,
    ) -> None:
        # 预算做成实例属性而不是直接读模块常量：调用方（get_ui_tree 的
        # max_depth/max_nodes/text_limit）需要按场景收紧或放宽，而默认值
        # 必须与历史行为完全一致，否则老调用方会突然拿到不同的树。
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        #: 单字段文本上限。None = 不截断（保持旧输出：AX 侧原本不透出长值
        #: 之外没有任何裁剪）。设值时截断必须带标记，静默切会让模型
        #: 以为那就是全文。
        self.text_limit = text_limit
        self.count = 0
        self.truncated = False
        #: 首次截断的原因（人类可读）。只说 truncated=true 时调用方无法
        #: 判断该放宽 depth 还是 nodes —— 两个参数调错了就白白重采一次。
        self.truncate_reason = ""
        #: AX 元素 → element_id，供 resolver 反查
        self.elements: list[Any] = []
        #: 本次遍历的完整 AX 树（包含被裁剪掉的节点），供选择逻辑使用
        self.ax_tree: TreeNode | None = None
        #: 元素标注（accepted 与否的原始白名单判定结果），供选择逻辑复用
        self.annotations: dict[str, bool] = {}
        #: 应用根节点的 AXMenuBar，遍历时整棵跳过
        self._menu_bar = menu_bar
        #: 元素键 → 已展开（防表格复用元素导致的指数级重复展开）
        self._children_idx: dict[Any, tuple[()]] = {}
        #: 元素键 → 单次访问的属性缓存（部分应用 AX IPC 极慢，重复读浪费严重）
        self._attrs: dict[Any, dict[str, Any]] = {}

    def _prefetch(self, el) -> None:
        """把本元素要读的属性一次拿完，后续 ``_a`` 全部命中内存。

        实测（本机 Antigravity 窗口 200 元素样本，同批 10 个属性）：
        逐属性 0.83ms/元素，批量 0.24ms/元素。批量通道不可用时静默退回
        逐属性：``get_attrs`` 返回 ``None`` 就什么都不写，``_a`` 后续自己读。
        """
        key = _element_key(el)
        cache = self._attrs.get(key)
        if cache is not None and cache:
            return
        got = get_attrs(el, _BULK_ATTRS)
        if got is None:
            return
        self._attrs.setdefault(key, {}).update(got)

    def _a(self, el, attr: str) -> Any:
        """带缓存的属性读取。同一元素、同一属性在一次遍历内只付一次 IPC。"""
        key = _element_key(el)
        cache = self._attrs.get(key)
        if cache is None:
            cache = self._attrs[key] = {}
        if attr in cache:
            return cache[attr]
        val = get_attr(el, attr)
        cache[attr] = val
        return val

    def _alloc_id(self) -> tuple[str, int]:
        idx = len(self.elements)
        self.elements.append(None)
        return f"e{idx}", idx

    def _read_bounds(self, el) -> Rect | None:
        """带缓存的 bounds 读取。AXPosition/AXSize 是两次独立 IPC。"""
        return _decode_bounds(self._a(el, A_POSITION), self._a(el, A_SIZE))

    def build_full(self, el, depth: int = 0) -> TreeNode:
        """采集完整 AX 树（不做白名单/透明容器裁剪），供选择逻辑使用。

        带三个保护：深度上限、同一元素只展开一次（表格会复用图标/手柄元素）、
        结论与子树无关的角色（``_STOP_SUBTREE_ROLES``）不展开。
        """
        node = TreeNode(element_id="", role=Role.UNKNOWN)
        if depth > self.max_depth:
            # 截断必须写成 truncated=True，而不只是记个原因：这里的子节点会被
            # 父节点当成空节点丢弃，下游 select 根本看不到这一层，也就没有机会
            # 补上标记。旧版本在这里静默丢子树，输出里 truncated 仍是 false，
            # 调用方会以为树就只有这么深。
            self.truncated = True
            if not self.truncate_reason:
                self.truncate_reason = f"max_depth={self.max_depth} 已满"
            return node

        if _is_menu_bar(el, self._menu_bar):
            return node

        # 同一 AXUIElement 在一次遍历里只展开一次：
        # 访达表格会把图标/手柄等元素跨行复用，重复展开是指数级的。
        # 键必须用 _element_key（CFHash/CFEqual），不能用 id()：
        # pyobjc 每次读属性都重新构造包装对象，id() 恒不相等。
        key = _element_key(el)
        if key in self._children_idx:
            return node
        self._children_idx[key] = ()
        self._prefetch(el)

        ax_role = self._a(el, A_ROLE)
        ax_role = str(ax_role) if ax_role else ""
        title = self._a(el, A_TITLE)
        label = str(title) if title else ""
        if not label:
            desc = self._a(el, A_DESC)
            label = str(desc) if desc else ""
        raw_value = self._a(el, A_VALUE)
        value = str(raw_value) if isinstance(raw_value, (str, int, float)) else None
        subrole = self._a(el, A_SUBROLE)
        secure = ax_role in _SECURE_ROLES or str(subrole) in _SECURE_ROLES
        if secure:
            # 密码框一律不给值，也不拿值当「无名叶子存活依据」
            value = None
        enabled = self._a(el, A_ENABLED)
        focused = self._a(el, A_FOCUSED)

        node.role = ROLE_MAP.get(ax_role) or Role.UNKNOWN
        node.label = label
        node.value = value
        # 与 UIA 侧保持一致：密码控件要能看出「不该读」而不是「是空的」。
        node.password = secure
        node.bounds = self._read_bounds(el)
        node.real_role = ax_role
        node.subrole = str(subrole) if subrole else ""
        # 动作列表与 has_action 同源：一次 IPC 拿两份结论，避免为了填
        # ``actions`` 再查一遍动作名（单元素 0.1ms，上千节点就是上百毫秒）。
        if node.role in _NO_ACTION_PROBE_ROLES:
            raw_actions: tuple[str, ...] = ()
        else:
            raw_actions = actions_of(el)
        node.actions = _supported_actions(raw_actions)
        # 文本类控件额外探一次可写性：``set_value`` 不是 AX 动作名，光看
        # action 列表永远报不出来，模型就会放弃赋值、改走「focus + 按键」，
        # 而按键要求前台且会被落点校验拦住。密码控件不探也不报——能写进去的
        # 密码同样会进日志与模型上下文，与快照侧「不读」的理由一致。
        if node.role in _SET_VALUE_PROBE_ROLES and not secure and value_settable(el):
            node.actions = (*node.actions, "set_value")
        node.has_action = bool(raw_actions) or "set_value" in node.actions
        node.elements_ref = el
        node.enabled = True if enabled is None else bool(enabled)
        node.focused = bool(focused)

        # 结论与子树无关的角色：不读 AXChildren，直接停在这里。
        # 这不是「猜」而是与 select() 的裁剪规则一一对应（网页区域不展开、
        # 滚动条族整棵丢弃），所以提前停爬不会改变任何输出。
        if ax_role in _STOP_SUBTREE_ROLES:
            return node

        kids = self._a(el, A_CHILDREN) or []
        cc: list[TreeNode] = []
        for child in kids:
            if _is_menu_bar(child, self._menu_bar):
                continue
            sub = self.build_full(child, depth + 1)
            if sub.real_role or sub.children:
                cc.append(sub)
        node.children = cc
        return node

    def select(self, full: TreeNode, depth: int = 0) -> list[TreeNode]:
        """策略层：在完整树上按白名单选择可对外暴露的节点（不碰 IPC）。

        返回该元素贡献出的节点列表：透明容器自身不输出、直接返回提升后的子节点；
        被丢弃的元素返回空列表。enabled/focused 直接沿用采集阶段读到的值。
        """
        if depth > self.max_depth:
            self.truncated = True
            if not self.truncate_reason:
                self.truncate_reason = f"max_depth={self.max_depth} 已满"
            return []
        if self.count >= self.max_nodes:
            self.truncated = True
            if not self.truncate_reason:
                self.truncate_reason = f"max_nodes={self.max_nodes} 已满"
            return []

        role = full.role

        # 滚动条/分隔条整棵丢弃：无名字、无信息量，语义上也不该被点击
        if full.real_role in _SCROLL_ROLES:
            return []
        if full.real_role == "AXButton" and full.subrole in _SCROLL_BUTTON_SUBROLES:
            return []

        # 网页区域不展开，交由 CDP 通道
        if role is Role.WEB_AREA:
            return [self._emit(full, [], keep_label=True)]

        children: list[TreeNode] = []
        for k in full.children:
            children.extend(self.select(k, depth + 1))

        # 透明容器：自身不输出，子节点提升
        if role is Role.UNKNOWN and full.real_role in TRANSPARENT_ROLES:
            return children

        label, value = full.label, full.value

        # 表格单元格自己往往无 title，文本挂在子节点里。
        # 真实数据（访达表格）显示：Cell 无 title、子节点是一堆 Text。
        # 这里把子节点文本折叠成 label，否则 Cell 会被当空叶子丢弃，
        # 父级表格就变成一堆没有名字的 Row。
        if not label and not value and children and role in (Role.CELL, Role.ROW):
            folded = " ".join(
                c.value or c.label for c in children if (c.value or c.label)
            ).strip()
            if folded:
                label = folded[:200]

        # 无名叶子：若自身有动作，就用真实角色名兜底（默认按钮/分组），
        # 否则整个节点对调用方毫无意义，直接丢弃。
        #
        # 两个例外：
        # 1. 密码框往往既无 title 又无 value（value 已被脱敏），但它是最该被找到的
        #    元素之一，按角色名保留。
        # 2. 未映射到白名单的新角色（SwiftUI / Electron 变体）：只要真有动作就保留，
        #    否则新增控件会在模型眼里凭空消失。
        if not children and not label and value is None:
            if full.password:
                label = full.subrole or full.real_role
            elif (role in _INTERACTIVE_ROLES or role is Role.UNKNOWN) and full.has_action:
                label = full.real_role or "(unnamed)"
            else:
                return []

        if self.count >= self.max_nodes:
            self.truncated = True
            if not self.truncate_reason:
                self.truncate_reason = f"max_nodes={self.max_nodes} 已满"
            return []

        return [self._emit(full, children, label=label)]

    def _clip(self, text: str | None) -> str | None:
        """按 ``text_limit`` 截断长文本，并显式标注被截这件事。

        UIA 侧的快照脚本用同样的标记格式：调用方在两条通道上看到同一句话，
        不会因为换了平台就把截断误读成「值就这么长」。
        """
        if text is None or self.text_limit is None or len(text) <= self.text_limit:
            return text
        return f"{text[: self.text_limit]}……(truncated, {len(text)} chars)"

    def _emit(self, full: TreeNode, children: list[TreeNode], label: str | None = None,
              keep_label: bool = False) -> TreeNode:
        eid, idx = self._alloc_id()
        self.elements[idx] = full.elements_ref
        self.count += 1
        return TreeNode(
            element_id=eid,
            role=full.role,
            real_role=full.real_role,
            subrole=full.subrole,
            native_label=full.label,
            label=(full.label if keep_label else label) or ("web content (use CDP)" if keep_label else ""),
            value=self._clip(full.value),
            enabled=full.enabled,
            focused=full.focused,
            bounds=full.bounds,
            children=children,
            # 动作能力必须跟着节点走到输出层：模型看不到它就只能猜，
            # 猜错就多付一次降级或一次失败。
            actions=full.actions,
            password=full.password,
        )

    def _children(self, el, depth: int) -> list[TreeNode]:
        kids = get_attr(el, A_CHILDREN) or []
        out: list[TreeNode] = []
        for child in kids:
            if self.count >= self.max_nodes:
                self.truncated = True
                if not self.truncate_reason:
                    self.truncate_reason = f"max_nodes={self.max_nodes} 已满"
                break
            out.extend(self.build(child, depth + 1))
        return out


#: AX IPC 单次往返的超时（秒）。
#: 默认情况下 AX 调用是**无上限阻塞**的：应用无响应（活动监视器实测全树采集 43s，
#: 卡死时更久）就会一直占着 MCP 的工作线程（anyio.to_thread 每个工具调用一个线程），
#: 堆满线程池后整个服务就无法再响应任何请求。
#: 2 秒是实测的折中：正常应用单属性往返 < 10ms，留两个数量级余量；
#: 卡死应用则在这个上限内快速失败，把「应用无响应」如实报给调用方。
AX_MESSAGING_TIMEOUT_SEC = 2.0


def app_element(pid: int):
    """创建应用级 AX 元素，并给整棵子树挂上消息超时。

    ``AXUIElementSetMessagingTimeout`` 是**按元素生效并向下继承**的，
    因此只需在应用根元素上设一次，后续所有属性读取都受这个上限约束。
    """
    AS = _AS()
    el = AS.AXUIElementCreateApplication(pid)
    try:
        AS.AXUIElementSetMessagingTimeout(el, AX_MESSAGING_TIMEOUT_SEC)
    except Exception:
        # 旧系统或某些受限元素没有这个 API；失败不应阻断采集
        pass
    return el


#: 新版 macOS 在 AX 窗口上挂的 CGWindowID。注意：实测 macOS 13+ 上该属性
#: 经常返回 nil（访达、文本编辑都是），所以只能作为"快速命中"手段，
#: 主匹配策略是下面的「AXPosition/AXSize 与 CGWindowBounds 精确比对」。
A_CG_WINDOW_ID = "AXWindowNumber"


def _find_ax_window(app, win: WindowInfo):
    """在应用的 AXWindows 里定位对应的 AX 窗口。按 pid 采集时找不到直接报错。

    匹配顺序：
    1. AXWindowNumber == CGWindowID（最快，但并非所有应用都提供）
    2. AXPosition / AXSize 与 CGWindowBounds 完全一致（坐标是逻辑点，可精确比较）
    匹配窗口而不是"最近窗口"很重要：菜单点开后弹出的无标题面板也会出现在
    AXWindows 里，误匹配会让整棵树指向错误的窗口。
    """
    want = win.bounds
    wins = get_attr(app, A_WINDOWS) or []
    for w in wins:
        wid = get_attr(w, A_CG_WINDOW_ID)
        if wid is not None and int(wid) == win.window_id:
            return w
    for w in wins:
        b = get_bounds(w)
        if b is None:
            continue
        if (
            abs(b.x - want.x) <= 1.0
            and abs(b.y - want.y) <= 1.0
            and abs(b.width - want.width) <= 1.0
            and abs(b.height - want.height) <= 1.0
        ):
            return w
    return None


def _raise_for_unmatched(win: WindowInfo, wins: list) -> None:
    """按 pid 采集时窗口对不上、但 AX 侧确实有其它窗口，必须报错。

    这时静默退回全应用采集会把菜单栏和所有窗口都拉一遍（活动监视器实测
    3000 节点 / 19.7s），而且元素会混进同一 ID 空间。
    """
    if not wins:
        raise ComputerUseError(
            ErrorCode.WINDOW_NOT_FOUND,
            f"进程 {win.pid} 的 AXWindows 为空（应用可能已最小化或未响应）",
            "恢复窗口后重新调用 list_windows，再用 window_id 精确指定",
        )
    listed = ", ".join(
        f"{get_attr(w, A_TITLE) or '(untitled)'}@{get_bounds(w)}" for w in wins[:5]
    )
    raise ComputerUseError(
        ErrorCode.WINDOW_NOT_FOUND,
        f"窗口 {win.window_id}（{win.title or 'untitled'}）在 AX 侧找不到对应窗口，"
        f"当前 AXWindows: [{listed}]",
        "窗口可能刚被移动/最小化；重新 list_windows 后再试",
    )


def snapshot(
    pid: int,
    window_id: int | None = None,
    adopt_window: bool = False,
    max_depth: int = MAX_DEPTH,
    max_nodes: int = MAX_NODES,
    text_limit: int | None = None,
) -> tuple[TreeSnapshot, list[Any]]:
    """采集某个进程的 AX 树。

    返回 (压缩树快照, 与 element_id 下标对齐的 AX 元素列表)。
    第二个返回值供 resolver 做 id → AXUIElement 反查。

    `window_id` 不为空时只采集该窗口的子树：
    访达这类多窗口应用，把「下载」「简介」等窗口一起展开会白白十几秒。

    `adopt_window`：调用方只给了 pid（由 mcp_server 先收敛到最靠前的窗口）。
    这种情况下窗口对不上必须报错——静默退回全树会让 20s 的白活白干，
    还会把菜单栏混进 ID 空间。窗口内部没有任何可输出节点时（如访达桌面）
    才回退到只扫该窗口的兄弟，避免空树。

    ``max_depth`` / ``max_nodes`` / ``text_limit`` 是预算参数，默认值等于
    模块常量（= 历史行为）。它们**只影响输出**，不影响 IPC 次数：裁剪发生在
    内存里的 ``select`` 阶段，采集仍是整棵。所以收紧预算省的是 token 与
    传输体积，不是时间——想省时间请用 ``query`` 或 ``window_id``。
    """
    started = time.perf_counter()
    # 采集入口先判能力：没有 AX 的平台（Windows）应当拿到明确的
    # PLATFORM_UNSUPPORTED，而不是在某个深层属性读取里冒出一个 ImportError。
    plat.require_accessibility()
    app = app_element(pid)
    menu_bar = get_attr(app, A_MENU_BAR)

    root = app
    ghost: WindowInfo | None = None
    win = None
    if window_id is not None:
        from ..windows import get_window

        target_win = get_window(window_id)
        win = _find_ax_window(app, target_win)
        if win is None and adopt_window:
            if not (get_attr(app, A_WINDOWS) or []):
                # 应用正处于最小化/无响应：CG 侧报告的是幽灵窗口，按窗口采集
                # 必然落空。此时退回全应用采集（本次实测 AX 侧本来就很快，
                # 形如 0.4s/278 节点的窗口），并以 ghost 标注告知调用方。
                ghost = target_win
            else:
                _raise_for_unmatched(target_win, get_attr(app, A_WINDOWS) or [])
        if win is not None:
            root = win

    builder = _Builder(
        menu_bar=menu_bar,
        max_depth=max_depth,
        max_nodes=max_nodes,
        text_limit=text_limit,
    )
    full = builder.build_full(root, depth=0)
    roots: list[TreeNode] = []

    if root is app:
        for top in full.children:
            roots.extend(builder.select(top, depth=1))
    else:
        roots.extend(builder.select(full, depth=0))
        if not roots:
            # 窗口存在但裁剪后为空（例如只剩桌面图标的访达窗口）：
            # 退一步扫该窗口的兄弟节点，至少给出可操作的界面元素。
            roots = _select_siblings(builder, app, win, menu_bar)

    elapsed = (time.perf_counter() - started) * 1000
    snap = TreeSnapshot(
        channel="ax",
        roots=roots,
        truncated=builder.truncated,
        truncated_reason=builder.truncate_reason or None,
        node_count=builder.count,
        elapsed_ms=elapsed,
        ghost_window=ghost,
    )
    return snap, builder.elements


def _select_siblings(builder: "_Builder", app, win, menu_bar) -> list[TreeNode]:
    """窗口自身无可用节点时的兜底：只扫应用根下、该窗口以外的兄弟节点。

    只扫一层且跳过菜单栏，避免退回「全量 20s」的老路。
    """
    out: list[TreeNode] = []
    for top in get_attr(app, A_CHILDREN) or []:
        if top == win or _is_menu_bar(top, menu_bar):
            continue
        node = builder.build_full(top, depth=1)
        out.extend(builder.select(node, depth=1))
        if builder.count >= builder.max_nodes or builder.truncated:
            break
    return out


def actions_of(el) -> tuple[str, ...]:
    # 注意：AXActions 不是可读属性，必须用 AXUIElementCopyActionNames 专门查询。
    try:
        # ``_AS()`` 在非 macOS 上直接抛 PLATFORM_UNSUPPORTED。动作列表是采集的
        # 附赠信息（``build_full`` 靠它判 has_action），不能让它把整次遍历带崩：
        # 与 ``value_settable`` 同一条理由——能力缺失只降级，不抛。
        AS = _AS()
        err, names = AS.AXUIElementCopyActionNames(el, None)
    except Exception:
        return ()
    if err != 0 or not names:
        return ()
    return tuple(str(a) for a in names)


def is_empty_tree(snap: TreeSnapshot) -> bool:
    """权限缺失或应用未暴露无障碍树时为真，触发视觉兜底。"""
    return snap.node_count == 0


def is_too_sparse(snap: TreeSnapshot) -> bool:
    return snap.node_count < 5
