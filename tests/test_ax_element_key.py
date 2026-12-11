"""元素身份键：跨包装对象去重，不同元素绝不合并。

背景（真机实测，pyobjc）：

- 同一底层 AX 元素连读两次 ``AXChildren``，拿到的是**两个不同的包装对象**
- 两个包装的 ``id()`` 相差数 GB，但 ``==`` 为 True、``hash()`` 相等
- 所以旧代码用 ``id(el)`` 做键时，「同一元素只展开一次」这条保护**完全失效**：
  表格跨行复用的图标/手柄会被逐行重复展开

修复后 ``_element_key`` 直接返回元素本身（dict 内部先 hash 定位、
再用 ``==`` 确认），碰撞不会误合并。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use.ax import provider  # noqa: E402
from computer_use.ax.provider import _Builder  # noqa: E402


class _Wrapper:
    """模拟 pyobjc 包装对象：同一底层身份 → ``==`` 为真、``hash`` 相等、``id`` 不同。

    ``attrs`` 是 AX 属性字典。``reads`` 用来观察某个包装上读了几次属性。
    """

    def __init__(self, ident: str, reads: list | None = None, **attrs) -> None:
        self.ident = ident
        self.attrs = attrs
        self.reads = reads if reads is not None else []

    # —— 模拟 CFEqual / CFHash ——
    def __eq__(self, other):
        return isinstance(other, _Wrapper) and self.ident == other.ident

    def __hash__(self):
        return hash(self.ident)

    def __repr__(self) -> str:
        return f"<Wrap {self.ident}>"


@pytest.fixture
def ax(monkeypatch):
    """离线 ``get_attr`` + 记录每次读取；bounds 恒为 None。"""
    log: list[tuple[str, str]] = []

    def fake_get_attr(el, attr):
        if isinstance(el, _Wrapper):
            log.append((el.ident, attr))
            return el.attrs.get(attr)
        return None

    monkeypatch.setattr(provider, "get_attr", fake_get_attr)
    monkeypatch.setattr(_Builder, "_read_bounds", lambda self, el: None)
    return log


# ---------------------------------------------------------------------------
# 键本身
# ---------------------------------------------------------------------------


def test_element_key_uses_cf_identity_not_id():
    """同一底层元素的两个包装必须映射到同一个键。"""
    a = _Wrapper("x")
    b = _Wrapper("x")
    assert id(a) != id(b), "前提：两个包装是两个不同的对象"
    assert provider._element_key(a) == provider._element_key(b)


def test_element_key_keeps_distinct_elements_apart():
    """不同底层元素的键必须不同 —— 键撞了会让节点静默消失。"""
    a = _Wrapper("x")
    b = _Wrapper("y")
    assert provider._element_key(a) != provider._element_key(b)


def test_element_key_falls_back_for_unhashable():
    """不可 hash 的包装退回 `id()`，行为不比旧版差，也不能抛异常。"""

    class _Unhashable:
        __hash__ = None  # type: ignore[assignment]

        def __eq__(self, other):
            return self is other

    el = _Unhashable()
    key = provider._element_key(el)
    assert key == ("id", id(el))
    assert provider._element_key(el) == key, "同一对象两次取键必须一致"


# ---------------------------------------------------------------------------
# 去重：同一元素跨行复用只展开一次
# ---------------------------------------------------------------------------


def test_reused_element_is_expanded_once(ax):
    """表格把同一个图标挂在两行下：它只该被展开一次。

    旧代码用 ``id()`` 做键，两个包装是不同对象 → 展开两次 → 真实项目里
    这是「指数级重复展开」的来源。
    """
    icon_a = _Wrapper("icon", AXRole="AXImage", AXTitle="图标")
    icon_b = _Wrapper("icon", AXRole="AXImage", AXTitle="图标")
    table = _Wrapper("table", AXRole="AXTable", AXChildren=[
        _Wrapper("row1", AXRole="AXRow", AXChildren=[icon_a]),
        _Wrapper("row2", AXRole="AXRow", AXChildren=[icon_b]),
    ])

    builder = _Builder()
    builder.build_full(table)

    expanded = {k.ident if isinstance(k, _Wrapper) else k for k in builder._children_idx}
    assert "icon" in expanded
    # 图标自身属性只读一轮（若被重复展开，AXRole 会被读两次以上）
    assert [i for (i, a) in ax if i == "icon" and a == "AXRole"].__len__() == 1


def test_distinct_siblings_both_survive(ax):
    """去重不能过度：两个不同的兄弟元素都必须出现在结果里。"""
    root = _Wrapper("root", AXRole="AXGroup", AXChildren=[
        _Wrapper("btn1", AXRole="AXButton", AXTitle="确定"),
        _Wrapper("btn2", AXRole="AXButton", AXTitle="取消"),
    ])
    node = _Builder().build_full(root)
    assert [c.label for c in node.children] == ["确定", "取消"]


# ---------------------------------------------------------------------------
# 属性缓存：同一元素、同一属性只付一次 IPC
# ---------------------------------------------------------------------------


def test_attribute_read_once_per_element(ax):
    """``_a`` 缓存必须按元素身份生效，否则同一元素会被反复读。

    这里让 build_full 走完一个元素：AXRole 会被内部多次需要，
    缓存生效时 ``get_attr`` 里只该出现一次。
    """
    _Builder().build_full(_Wrapper("only", AXRole="AXButton", AXTitle="按钮"))
    role_reads = [1 for (_i, a) in ax if a == "AXRole"]
    assert len(role_reads) == 1


def test_cache_hits_across_wrappers(ax):
    """跨包装读同一属性也要命中缓存 —— 这是 ``id()`` 时代最亏的地方。"""
    first = _Wrapper("shared", AXRole="AXButton", AXTitle="A")
    builder = _Builder()
    builder._a(first, "AXTitle")

    second = _Wrapper("shared", AXRole="AXButton", AXTitle="A")
    assert builder._a(second, "AXTitle") == "A"

    title_reads = [1 for (_i, a) in ax if a == "AXTitle"]
    assert len(title_reads) == 1, "两次读取应只付一次 IPC"


def test_cache_does_not_leak_between_elements(ax):
    """缓存不能串元素：不同元素的同名属性必须各读一次。"""
    builder = _Builder()
    builder._a(_Wrapper("e1", AXTitle="一"), "AXTitle")
    builder._a(_Wrapper("e2", AXTitle="二"), "AXTitle")
    assert len([1 for (_i, a) in ax if a == "AXTitle"]) == 2
