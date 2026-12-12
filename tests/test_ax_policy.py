"""AX 树的策略层（纯逻辑）单测 + 真实 AX 访问的只读冒烟测试。

AX 访问部分不依赖 pyobjc 的具体版本，在缺少该框架的环境下自动跳过。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use.ax.provider import ROLE_MAP, _Builder, _find_ax_window  # noqa: E402
from computer_use.types import Rect, Role, TreeNode, WindowInfo  # noqa: E402


def _full(role: Role, real: str, label: str = "", value=None, children=(), bounds=None,
          subrole: str = "", has_action: bool = False) -> TreeNode:
    """构造一个"完整 AX 树"节点，模拟 build_full 的输出。"""
    n = TreeNode(element_id="", role=role, label=label, value=value, bounds=bounds)
    n.real_role = real
    n.subrole = subrole
    n.has_action = has_action
    n.children = list(children)
    return n


# ---------------------------------------------------------------------------
# ROLE_MAP
# ---------------------------------------------------------------------------


def test_role_map_covers_plain_ax_names():
    assert ROLE_MAP["AXButton"] is Role.BUTTON
    assert ROLE_MAP["AXStaticText"] is Role.TEXT
    assert ROLE_MAP["AXTextArea"] is Role.TEXT_AREA
    assert ROLE_MAP["AXCell"] is Role.CELL


def test_role_map_aliases_new_flat_roles():
    """macOS 13+ 的扁平角色名不能退化成 Unknown。"""
    assert ROLE_MAP["AXHeading"] is Role.TEXT
    assert ROLE_MAP["AXImage"] is Role.ICON
    assert ROLE_MAP["AXComboBox"] is Role.DROP_DOWN
    assert ROLE_MAP["AXGrid"] is Role.TABLE


def test_role_map_excludes_uninteresting_roles():
    """AXMenuBar 这类角色由 snapshot 直接整棵跳过，不应混进白名单。"""
    assert "AXMenuBar" not in ROLE_MAP


# ---------------------------------------------------------------------------
# select：白名单 / 透明容器提升 / 空叶子丢弃
# ---------------------------------------------------------------------------


def _select(full: TreeNode) -> list[TreeNode]:
    """与 snapshot 一致：对完整树的顶层节点逐个 select，返回去扁平化后的列表。"""
    b = _Builder()
    return b.select(full)


def test_transparent_container_is_hoisted():
    """AXGroup 自身不输出，子节点提升到上一层。"""
    btn = _full(Role.BUTTON, "AXButton", label="确定")
    group = _full(Role.UNKNOWN, "AXGroup", children=[btn])
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[group]))
    assert [n.label for n in out] == ["W"]
    assert [c.label for c in out[0].children] == ["确定"]


def test_empty_leaf_is_dropped():
    empty = _full(Role.UNKNOWN, "AXGroup")
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[empty]))
    assert out[0].children == []


def test_cell_label_is_folded_from_children():
    """访达表格：Cell 无 title，文本在子节点里，必须折叠成 label。"""
    t1 = _full(Role.TEXT, "AXStaticText", value="下载")
    t2 = _full(Role.TEXT, "AXStaticText", value="12 项")
    cell = _full(Role.CELL, "AXCell", children=[t1, t2])
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[cell]))
    assert out[0].children[0].label == "下载 12 项"


def test_cell_without_any_text_is_dropped():
    cell = _full(Role.CELL, "AXCell", children=[_full(Role.UNKNOWN, "AXGroup")])
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[cell]))
    assert out[0].children == []


def test_web_area_is_kept_as_placeholder():
    web = _full(Role.WEB_AREA, "AXWebArea", children=[_full(Role.BUTTON, "AXButton", label="inner")])
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[web]))
    # WEB_AREA 本身保留，但其内部节点不展开（由 CDP 通道负责）
    assert [n.role for n in out[0].children] == [Role.WEB_AREA]


def test_ids_are_allocated_dense_and_align_with_elements():
    b = _Builder()
    btn_a = _full(Role.BUTTON, "AXButton", label="A")
    btn_b = _full(Role.BUTTON, "AXButton", label="B")
    full = _full(Role.WINDOW, "AXWindow", label="W", children=[btn_a, btn_b])
    roots = b.select(full)
    ids = sorted([roots[0].element_id] + [c.element_id for c in roots[0].children], key=lambda s: int(s[1:]))
    assert ids == ["e0", "e1", "e2"]
    assert len(b.elements) == 3
    # 测试桩没有真实 AX 元素：elements 槽位与 ID 下标对齐即可
    assert b.elements == [None, None, None]


def test_max_nodes_truncates():
    from computer_use.ax import provider

    b = _Builder()
    kids = [_full(Role.BUTTON, "AXButton", label=f"b{i}") for i in range(provider.MAX_NODES + 50)]
    full = _full(Role.WINDOW, "AXWindow", label="W", children=kids)
    b.select(full)
    assert b.truncated
    # MAX_NODES 是硬上限，不能因为"先递归再判断"多出一个
    assert b.count <= provider.MAX_NODES


def test_node_bounds_survive_selection():
    btn = _full(Role.BUTTON, "AXButton", label="A", bounds=Rect(10, 20, 30, 40))
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[btn]))
    assert out[0].children[0].bounds == Rect(10, 20, 30, 40)


# ---------------------------------------------------------------------------
# 噪声裁剪：滚动条 / 无名交互控件 / 标题栏幽灵按钮
# ---------------------------------------------------------------------------


def test_scroll_bar_subtree_is_dropped():
    """滚动条及其按钮实测单窗口能贡献 50+ 个无名节点，整棵丢弃。"""
    bar = _full(Role.UNKNOWN, "AXScrollBar", children=[
        _full(Role.BUTTON, "AXButton", label="", subrole="AXIncrementArrow",
              has_action=True),
    ])
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[bar]))
    assert [c.label for c in out[0].children] == []


def test_scroll_subrole_button_is_dropped_even_when_renamed():
    btn = _full(Role.BUTTON, "AXButton", label="page", subrole="AXIncrementPage",
                has_action=True)
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[btn]))
    assert out[0].children == []


def test_unnamed_but_actionable_button_keeps_real_role():
    """标题栏的关闭/最小化按钮没有任何 title/description，但有 AXPress。"""
    btn = _full(Role.BUTTON, "AXButton", subrole="AXCloseButton", has_action=True)
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[btn]))
    assert [c.label for c in out[0].children] == ["AXButton"]


def test_unnamed_non_actionable_leaf_is_dropped():
    """光秃秃的 AXStaticText（无 title/value）没有信息量，必须丢弃。"""
    txt = _full(Role.TEXT, "AXStaticText")
    out = _select(_full(Role.WINDOW, "AXWindow", label="W", children=[txt]))
    assert out[0].children == []


# ---------------------------------------------------------------------------
# 密码框脱敏：值绝不能进树
# ---------------------------------------------------------------------------


class _FakeEl:
    """用属性字典模拟一个 AXUIElement，让 build_full 能离线跑完。"""

    def __init__(self, **attrs) -> None:
        self.attrs = attrs


def _build_full_offline(monkeypatch, el):
    from computer_use.ax import provider

    monkeypatch.setattr(provider, "get_attr", lambda e, attr: e.attrs.get(attr))
    # 离线替身不是真的 AXUIElement，批量读必然不可用；显式关掉它，
    # 让 _a 回退到上面这个字典替身（与真机上的降级路径一致）。
    monkeypatch.setattr(provider, "get_attrs", lambda e, attrs: None)
    monkeypatch.setattr(provider._Builder, "_read_bounds", lambda self, e: None)
    # 动作列表必须走 AXUIElementCopyActionNames（AXActionNames 作为属性读不到），
    # 离线替身直接把这个专用查询映射回字典里的同名项。
    monkeypatch.setattr(
        provider, "actions_of", lambda e: tuple(e.attrs.get("AXActionNames") or ())
    )
    return provider._Builder().build_full(el)


def test_secure_text_field_value_is_redacted(monkeypatch):
    """AXSecureTextField 的 AXValue 是**用户输入的真实字符**（不是圆点）。

    直接写进树就等于把密码送进模型上下文与日志。必须整类抹掉值。
    """
    el = _FakeEl(AXRole="AXSecureTextField", AXValue="hunter2",
                 AXTitle="密码", AXActionNames=["AXConfirm"])
    node = _build_full_offline(monkeypatch, el)
    assert node.role is Role.TEXT_FIELD
    assert node.value is None, "密码框的值永远不能出现在树里"
    assert node.label == "密码"
    # 只把值抹成 None 不够：输出会与「空输入框」一模一样，调用方会反复输入。
    assert node.password is True
    assert node.to_dict()["password"] is True
    assert "value" not in node.to_dict()


def test_plain_text_field_is_not_marked_password(monkeypatch):
    """普通输入框不能带 password 标记，否则调用方会绕开它改用 type_text。"""
    el = _FakeEl(AXRole="AXTextField", AXValue="张三", AXTitle="姓名")
    node = _build_full_offline(monkeypatch, el)
    assert node.value == "张三"
    assert node.password is False
    assert "password" not in node.to_dict()


def test_unnamed_secure_field_survives_selection(monkeypatch):
    """密码框往往既无 title 又无 value（value 已脱敏），但它最该被找到。"""
    el = _FakeEl(AXRole="AXSecureTextField", AXValue="hunter2", AXActionNames=["AXConfirm"])
    full = _build_full_offline(monkeypatch, el)
    out = _Builder().select(full)
    assert [n.label for n in out] == ["AXSecureTextField"]
    assert out[0].value is None


def test_unknown_role_with_action_is_kept(monkeypatch):
    """SwiftUI / Electron 的新角色不在白名单里，但有动作就不能凭空消失。"""
    el = _FakeEl(AXRole="AXSomeNewThing", AXActionNames=["AXPress"])
    full = _build_full_offline(monkeypatch, el)
    out = _Builder().select(full)
    assert [n.label for n in out] == ["AXSomeNewThing"]


# ---------------------------------------------------------------------------
# 按 pid 采集：窗口匹配必须严格，不允许"最近窗口"
# ---------------------------------------------------------------------------


class _FakeApp:
    """用字节串模拟 AX 应用根：get_attr 对 str 返回 None，因此先 monkeypatch。

    这里不碰 IPC，只验证 _find_ax_window 把属性当成 AXWindows/位置读的契约。
    """

    def __init__(self, title: str, bounds: Rect) -> None:
        self.title = title
        self.bounds = bounds


def test_find_ax_window_matches_by_geometry_and_rejects_moved(monkeypatch):
    from computer_use.ax import provider

    target = _FakeApp("target", Rect(100, 100, 400, 300))
    other = _FakeApp("other", Rect(600, 600, 400, 300))
    monkeypatch.setattr(provider, "get_attr", lambda el, attr: (
        [target, other] if attr == provider.A_WINDOWS else None
    ))
    monkeypatch.setattr(provider, "get_bounds", lambda el: el.bounds)

    win = WindowInfo(window_id=1, pid=9, app="T", title="target",
                     bounds=Rect(100, 100, 400, 300))
    assert _find_ax_window(object(), win) is target

    # 窗口被挪走 500pt：不能靠"位置接近"凑活，必须判定不匹配
    moved = WindowInfo(window_id=1, pid=9, app="T", title="target",
                       bounds=Rect(600, 600, 400, 300))
    assert _find_ax_window(object(), moved) is other

    ghost = WindowInfo(window_id=1, pid=9, app="T", title="target",
                       bounds=Rect(0, 0, 10, 10))
    assert _find_ax_window(object(), ghost) is None


# ---------------------------------------------------------------------------
# 真实 AX 访问冒烟（只读，不产生任何输入事件）
# ---------------------------------------------------------------------------


def _ax_available() -> bool:
    try:
        import ApplicationServices  # noqa: F401
        import Quartz  # noqa: F401
    except Exception:
        return False
    return True


@pytest.mark.skipif(not _ax_available(), reason="缺少 pyobjc（离线环境）")
def test_live_ax_self_process_is_readable():
    """对自己的进程调用 AX 接口：验证 pyobjc 常量比较与 AXError 归一都是对的。

    AXUIElementCreateApplication 总是返回对象；属性读取在无权限时不抛异常，
    这正是 get_attr 契约要保证的行为。
    """
    from computer_use.ax import provider

    el = provider.app_element(os.getpid())
    assert el is not None
    provider.get_attr(el, "AXTitle")
    provider.get_attr(el, "AXRole")
    assert isinstance(provider.actions_of(el), tuple)
