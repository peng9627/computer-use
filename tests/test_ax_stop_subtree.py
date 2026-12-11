"""采集阶段停爬：结论与子树无关的角色不该把子树爬完再扔。

背景（真机实测，Chrome 单窗口）：

- 网页内容在 AX 里是一整棵 ``AXWebArea`` 子树：5572 个元素
  （2985 ``AXGroup`` + 2407 ``AXStaticText`` + 117 ``AXButton`` …）
- ``select()`` 对 ``AXWebArea`` 只输出一个 ``web content (use CDP)`` 占位节点，
  子树整棵丢弃 → 前面爬的那 5572 个元素是纯浪费
- 真机耗时 4236ms；在 ``build_full`` 里提前停爬后 47ms，输出逐字段一致

滚动条族（``_SCROLL_ROLES``）同理：``select()`` 直接 ``return []``，
子树内容不影响结论。这两个集合共用一份 ``_STOP_SUBTREE_ROLES``，
避免以后只改一处而漏掉另一处。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use.ax import provider  # noqa: E402
from computer_use.ax.provider import _Builder  # noqa: E402


class _FakeEl:
    """用属性字典模拟 AXUIElement。"""

    def __init__(self, **attrs) -> None:
        self.attrs = attrs


@pytest.fixture
def reads(monkeypatch):
    """让 build_full 完全离线，并记录每次 ``(元素, 属性)`` 读取。

    bounds 恒为 None（AXUIElement 的 AXPosition/AXSize 解析需要真框架）。
    """
    log: list[tuple[int, str]] = []

    def fake_get_attr(el, attr):
        log.append((id(el), attr))
        return el.attrs.get(attr)

    monkeypatch.setattr(provider, "get_attr", fake_get_attr)
    monkeypatch.setattr(_Builder, "_read_bounds", lambda self, el: None)
    return log


def _read_attrs(log) -> list[str]:
    return [attr for (_eid, attr) in log]


def _touched(log, *els) -> bool:
    ids = {id(e) for e in els}
    return any(eid in ids for (eid, _a) in log)


# ---------------------------------------------------------------------------
# 停爬集合本身
# ---------------------------------------------------------------------------


def test_stop_subtree_roles_covers_web_area_and_scroll_family():
    """停爬集合必须覆盖「select() 里结论与子树无关」的那几类角色。"""
    assert "AXWebArea" in provider._STOP_SUBTREE_ROLES
    assert provider._SCROLL_ROLES <= provider._STOP_SUBTREE_ROLES


def test_stop_subtree_roles_does_not_swallow_container_roles():
    """透明容器（AXGroup/AXScrollArea…）的子节点要提升，**不能**停爬。

    这是最容易写错的一条：``AXScrollArea`` 名字里带 Scroll，但它是透明容器，
    停爬会把整个列表/滚动内容一起吞掉。
    """
    for role in ("AXGroup", "AXLayoutArea", "AXScrollArea", "AXGenericElement"):
        assert role not in provider._STOP_SUBTREE_ROLES, f"{role} 是透明容器，必须展开"


# ---------------------------------------------------------------------------
# 行为：停爬角色不读 AXChildren
# ---------------------------------------------------------------------------


def test_web_area_children_are_never_read(reads):
    """AXWebArea 的 AXChildren 一次都不该被读 —— 读了就是白付 IPC。"""
    grandchild = _FakeEl(AXRole="AXStaticText", AXValue="正文")
    child = _FakeEl(AXRole="AXGroup", AXChildren=[grandchild])
    node = _Builder().build_full(_FakeEl(AXRole="AXWebArea", AXChildren=[child]))

    assert node.real_role == "AXWebArea"
    assert node.children == [], "网页区域的子树不该出现在采集结果里"
    assert "AXChildren" not in _read_attrs(reads)
    assert not _touched(reads, child, grandchild), "子元素一个属性都不该被读"


def test_web_area_node_itself_is_still_complete(reads):
    """停爬只砍子树：节点自身的角色/标题/value 仍要采集到位。

    ``select()`` 要用 label 生成占位节点；label 缺了会退化成默认文案，
    所以「省 IPC」只能省在子树上。

    注意 ``has_action`` 对 ``AXWebArea`` 恒为 False —— 它在
    ``_NO_ACTION_PROBE_ROLES`` 里（静态角色不付动作探测的 IPC），
    这不是停爬导致的。
    """
    node = _Builder().build_full(
        _FakeEl(AXRole="AXWebArea", AXTitle="文档", AXRole2=None)
    )
    assert node.label == "文档"
    assert node.role is provider.Role.WEB_AREA
    assert node.real_role == "AXWebArea"
    # 自身属性照常读（角色/title/value/enabled/focused/subrole）
    assert "AXTitle" in _read_attrs(reads)
    assert "AXRole" in _read_attrs(reads)


def test_scroll_bar_subtree_is_not_read(reads):
    """滚动条族同样停爬：select() 对它们直接 return []。"""
    child = _FakeEl(AXRole="AXButton", AXSubrole="AXIncrementArrow")
    node = _Builder().build_full(_FakeEl(AXRole="AXScrollBar", AXChildren=[child]))

    assert node.children == []
    assert "AXChildren" not in _read_attrs(reads)
    assert not _touched(reads, child)


def test_normal_container_still_expands(reads):
    """反向守卫：普通容器的子树必须照常展开，停爬不能变成「整棵都不爬」。"""
    leaf = _FakeEl(AXRole="AXButton", AXTitle="确定")
    root = _FakeEl(AXRole="AXWindow", AXChildren=[
        _FakeEl(AXRole="AXGroup", AXChildren=[leaf]),
    ])
    node = _Builder().build_full(root)

    assert [c.real_role for c in node.children[0].children] == ["AXButton"]
    assert _touched(reads, leaf)


# ---------------------------------------------------------------------------
# 等价性：停爬前后 select() 的输出完全一致
# ---------------------------------------------------------------------------


def _render(tree) -> list[dict]:
    """用透明容器当根，直接看子节点提升后的输出（避开窗口自身那一层）。"""
    builder = _Builder()
    return [n.to_dict() for n in builder.select(builder.build_full(tree))]


def test_pruned_and_full_build_produce_same_tree(reads, monkeypatch):
    """同一棵含网页区域的树，停爬版与「全爬后由 select 裁剪」版输出必须一致。

    这条是这次改动的核心契约：提前停爬是**纯优化**，不是行为变更。
    """
    page_items = [_FakeEl(AXRole="AXStaticText", AXValue=f"第{i}行") for i in range(50)]
    tree = _FakeEl(AXRole="AXGroup", AXChildren=[
        _FakeEl(AXRole="AXButton", AXTitle="刷新"),
        _FakeEl(AXRole="AXWebArea", AXTitle="页面", AXChildren=[
            _FakeEl(AXRole="AXGroup", AXChildren=page_items),
        ]),
    ])

    pruned = _render(tree)

    # 关闭停爬，复现「全爬 → select 才裁剪」的老路径
    monkeypatch.setattr(provider, "_STOP_SUBTREE_ROLES", frozenset())
    unpruned = _render(tree)

    assert pruned == unpruned
    # 确认这棵树真的走到了网页区域分支，否则等价性是空对空
    assert any(n.get("role") == provider.Role.WEB_AREA for n in pruned)


def test_pruning_keeps_sibling_order(reads):
    """停爬不能让同级节点顺序错乱：模型是按顺序定位的。"""
    tree = _FakeEl(AXRole="AXGroup", AXChildren=[
        _FakeEl(AXRole="AXButton", AXTitle="A"),
        _FakeEl(AXRole="AXWebArea", AXTitle="页面", AXChildren=[
            _FakeEl(AXRole="AXButton", AXTitle="网页内按钮"),
        ]),
        _FakeEl(AXRole="AXButton", AXTitle="B"),
    ])
    labels = [n["label"] for n in _render(tree)]
    assert labels == ["A", "页面", "B"], "网页区域占一个位置，且不吃掉两侧兄弟"


def test_web_area_placeholder_marks_use_cdp(reads):
    """占位节点必须提示模型「这里要走 CDP」，否则模型会以为页面是空的。"""
    tree = _FakeEl(AXRole="AXGroup", AXChildren=[
        _FakeEl(AXRole="AXWebArea", AXChildren=[
            _FakeEl(AXRole="AXStaticText", AXValue="正文"),
        ]),
    ])
    nodes = _render(tree)
    assert len(nodes) == 1
    assert nodes[0]["role"] == provider.Role.WEB_AREA
    assert "CDP" in nodes[0]["label"]
