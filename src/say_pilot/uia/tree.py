"""UIA 元素列表 → 压缩树。

``win.snapshot`` 给出的是**深度优先前序**的扁平列表，每项带 ``depth``。
这里把它还原成父子结构，并把 UIA 的 ``ControlType`` 映射到项目统一的
``Role`` 枚举，让上层（resolver / MCP 工具）不必区分 AX 与 UIA。

为什么不直接复刻 AX 那套 ``_Builder``：AX 的采集是「按需读属性」的递归，
每次 ``AXUIElementCopyAttributeValue`` 都是一次跨进程 IPC，所以它需要裁剪、
缓存、透明节点折叠。UIA 的一次快照已经把整棵子树取回来了，这里只做纯内存
的转换，套用 AX 的裁剪规则反而会丢掉 UIA 本来就能廉价拿到的信息。
"""

from __future__ import annotations

from typing import Any

from ..types import Rect, Role, TreeNode

#: UIA ``ControlType.ProgrammaticName`` → 对外角色。
#: 键包含 ``ControlType.`` 前缀，与 PowerShell 侧原样输出的保持一致。
_ROLE_MAP: dict[str, Role] = {
    "ControlType.Button": Role.BUTTON,
    "ControlType.CheckBox": Role.CHECKBOX,
    "ControlType.RadioButton": Role.RADIO,
    "ControlType.MenuItem": Role.MENU_ITEM,
    "ControlType.Edit": Role.TEXT_FIELD,
    "ControlType.Document": Role.TEXT_AREA,
    "ControlType.Hyperlink": Role.LINK,
    "ControlType.Text": Role.TEXT,
    "ControlType.Image": Role.ICON,
    "ControlType.ListItem": Role.ROW,
    "ControlType.DataItem": Role.ROW,
    "ControlType.TreeItem": Role.ROW,
    "ControlType.DataGrid": Role.TABLE,
    "ControlType.Table": Role.TABLE,
    "ControlType.List": Role.TABLE,
    "ControlType.Tree": Role.TABLE,
    "ControlType.TabItem": Role.TAB,
    "ControlType.Tab": Role.TAB,
    "ControlType.ComboBox": Role.DROP_DOWN,
    "ControlType.Slider": Role.SLIDER,
    "ControlType.Window": Role.WINDOW,
    "ControlType.Pane": Role.WINDOW,
}

#: 这些控件类型自身没有信息量，只保留子树。
#: UIA 里 ``Group`` / ``Custom`` 几乎总是布局容器，留在树里只会让模型
#: 看到一串无名节点；``Pane`` 比较暖昧——WinForms 控件就暴露成 Pane，
#: 那是真正的可操作元素，所以只在既无 AutomationId 又无 Name 时才折叠。
_TRANSPARENT_TYPES: frozenset[str] = frozenset({"ControlType.Group", "ControlType.Custom"})


def _is_transparent(control_type: str, automation_id: str, name: str) -> bool:
    if control_type in _TRANSPARENT_TYPES:
        return True
    return control_type == "ControlType.Pane" and not automation_id and not name


#: 能接受语义动作的角色。住树里但不在这里的元素照样输出，
#: 只是不带 ``has_action``——调用方据此知道「能读不能点」。
_ACTIONABLE: frozenset[Role] = frozenset(
    {
        Role.BUTTON,
        Role.CHECKBOX,
        Role.RADIO,
        Role.MENU_ITEM,
        Role.LINK,
        Role.TAB,
        Role.ROW,
        Role.SLIDER,
        Role.DROP_DOWN,
    }
)


def _role_of(control_type: str) -> Role:
    return _ROLE_MAP.get(control_type or "", Role.UNKNOWN)


def _rect_of(bounds: Any) -> Rect | None:
    if not isinstance(bounds, dict):
        return None
    try:
        w = float(bounds.get("width") or 0)
        h = float(bounds.get("height") or 0)
        if w <= 0 or h <= 0:
            return None
        return Rect(
            x=float(bounds.get("x") or 0),
            y=float(bounds.get("y") or 0),
            width=w,
            height=h,
        )
    except (TypeError, ValueError):
        return None


def build(elements: list[dict[str, Any]]) -> tuple[list[TreeNode], list[dict[str, Any]]]:
    """把扁平 UIA 列表还原成树。

    返回 ``(roots, flat)``：``roots`` 是对外输出的压缩树，``flat`` 是与
    ``elements`` **等长同序**的节点列表，且节点的 ``element_id`` 记为它在
    ``flat`` 里的下标（``e0``..``eN``）——resolver 用这个下标把 ``e*`` 编号
    绑回原始元素，顺序一旦错位就会让编号指向别的控件。

    透明容器（布局用的 Pane / Group）的子树被提升到父级，容器本身不出现在
    结果里；但它的元素仍然占着 ``flat`` 里的位置，所以 resolv 回查不受影响。
    """
    roots: list[TreeNode] = []
    flat: list[TreeNode] = []
    #: ``levels[d]`` 是「深度 d 的节点该挂到哪个列表」。根层的父列表就是 ``roots``。
    levels: list[list[TreeNode]] = [roots]

    for index, el in enumerate(elements):
        depth = max(0, int(el.get("depth") or 0))
        control_type = str(el.get("control_type") or "")
        role = _role_of(control_type)
        automation_id = str(el.get("automation_id") or "")
        name = str(el.get("name") or "")
        # ``value`` 只在快照侧读过（非密码控件）才会有；密码控件永远拿不到值。
        # 两者分开读出，是为了让「没读到」与「是空的」在树里也能区分：
        # 只看 value 缺失无法判断该不该重输。
        is_password = bool(el.get("is_password"))
        value = el.get("value")
        # 动作来自快照侧的 Pattern 探测；侧路（老快照 / 测试夹具）没有这个字段时
        # 退回按角色白名单推断，保证不会让 has_action 变成「全 False」。
        raw_actions = el.get("actions")
        if isinstance(raw_actions, list):
            actions = tuple(str(a) for a in raw_actions if a)
        else:
            actions = (("press",) if role in _ACTIONABLE else ())

        node = TreeNode(
            # 编号必须与 ``elements`` 下标一致：resolver 重编 e* 时靠它反查
            # 原始元素，全写成同一个占位值会让每个待号都指到第一个控件。
            element_id=f"e{index}",
            role=role,
            label=name or automation_id,
            # 密码控件即使意外带回了值也不输出：一道保险，不依赖快照侧的不读。
            value=None if is_password else (None if value is None else str(value)),
            password=is_password,
            enabled=bool(el.get("enabled", True)),
            bounds=_rect_of(el.get("bounds")),
            real_role=control_type,
            actions=actions,
            has_action=bool(actions),
        )
        flat.append(node)
        node.elements_ref = el

        # 前序遍历保证 depth 最多 +1，但容器在遍历中被销毁会造成空洞。
        # 补齐比越界安全：缺的那层就当是「继续挂在同一个父级下」。
        while len(levels) <= depth:
            levels.append(levels[-1])

        parent = levels[depth]
        if _is_transparent(control_type, automation_id, name) and depth > 0:
            # 透明容器：自己不输出，子节点直接挂到它所在的这一层。
            levels = levels[: depth + 1]
            continue

        parent.append(node)
        levels = levels[: depth + 1] + [node.children]

    return roots, flat
