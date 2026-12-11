"""resolver 的两条 ID 不变量：`v*` 不被取树覆盖、`e*` 编号跨快照不复用。

这两条都是从「v*/c* 共用 _id_scope 会不会串号」这条线索追出来的真实缺陷
（复现见 commit 说明），比原疑点严重：

1. `load_ax` 原先用新表替换整个作用域 → 刚 `register_points` 登记的 `v3`
   在下一次 `get_ui_tree` 后凭空消失，报「不存在于当前树中」。
2. provider 每次采集都从 `e0` 重新发号，配上整表替换，旧的 `e0` 会「复活」
   并指向刷新后恰好排在第 0 位的元素——元素顺序一变就点错东西，**而且不报错**。
   这类静默错位比过期更危险，因为过期至少会拒绝执行。
"""

from __future__ import annotations

import time

import pytest

from computer_use.resolver import Resolver
from computer_use.types import (
    ComputerUseError,
    ErrorCode,
    Rect,
    Role,
    TreeSnapshot,
    TreeNode,
)


def _snap(labels: list[str]) -> TreeSnapshot:
    """模拟 provider 的输出：编号永远从 e0 开始，与上次快照无关。"""
    return TreeSnapshot(
        channel="ax",
        roots=[
            TreeNode(element_id=f"e{i}", role=Role.BUTTON, label=lb)
            for i, lb in enumerate(labels)
        ],
        node_count=len(labels),
    )


def _ids(r: Resolver, pid: int = 7, wid: int = 9) -> list[str]:
    return sorted(r.list_ids(pid, wid))


# --------------------------------------------------------------------------
# v* 必须存活
# --------------------------------------------------------------------------


def test_vision_ids_survive_ax_reload():
    r = Resolver()
    r.register_coord(7, 9, [("v0", Role.BUTTON, "看图定位", Rect(0, 0, 10, 10), 0.9)])
    r.load_ax(7, 9, _snap(["保存", "取消"]), [])

    assert "v0" in _ids(r)
    t = r.resolve(7, 9, "v0")
    assert t.kind == "coord"
    assert t.label == "看图定位"


def test_vision_ids_survive_repeated_reloads():
    r = Resolver()
    r.register_coord(7, 9, [("v0", Role.BUTTON, "看图定位", Rect(0, 0, 10, 10), 0.9)])
    for labels in (["a"], ["b"], ["c"]):
        r.load_ax(7, 9, _snap(labels), [])
    assert "v0" in _ids(r)


# --------------------------------------------------------------------------
# e* 编号不复用
# --------------------------------------------------------------------------


def test_old_ax_id_is_stale_after_reload():
    """刷新后旧编号必须拒绝，绝不能指向新快照里同下标的元素。"""
    r = Resolver()
    r.load_ax(7, 9, _snap(["保存", "取消"]), [])
    assert r.resolve(7, 9, "e0").label == "保存"

    # 界面变了：第 0 位换成了完全不同的元素
    r.load_ax(7, 9, _snap(["删除全部"]), [])

    with pytest.raises(ComputerUseError) as ei:
        r.resolve(7, 9, "e0")
    assert ei.value.code == ErrorCode.STALE_ELEMENT


def test_new_ids_do_not_overlap_previous_snapshot():
    r = Resolver()
    r.load_ax(7, 9, _snap(["a", "b"]), [])
    first = set(_ids(r))

    r.load_ax(7, 9, _snap(["c"]), [])
    second = set(_ids(r)) - first

    assert second, "新快照应该有编号"
    assert not (first & second), f"编号区间重叠：{first & second}"


def test_ax_id_survives_within_same_snapshot():
    """同一次快照内编号稳定，不受后续遍历顺序影响。"""
    r = Resolver()
    r.load_ax(7, 9, _snap(["a", "b", "c"]), [])
    assert r.resolve(7, 9, "e0").label == "a"
    assert r.resolve(7, 9, "e1").label == "b"
    assert r.resolve(7, 9, "e2").label == "c"


def test_nested_tree_ids_are_unique():
    """深度优先遍历里父子共享游标，各自从 base 起步会撞号。"""
    snap = TreeSnapshot(
        channel="ax",
        roots=[
            TreeNode(
                element_id="e0",
                role=Role.WINDOW,
                label="主窗口",
                children=[
                    TreeNode(element_id="e1", role=Role.BUTTON, label="保存"),
                    TreeNode(
                        element_id="e2",
                        role=Role.UNKNOWN,
                        label="组",
                        children=[
                            TreeNode(element_id="e3", role=Role.BUTTON, label="删除"),
                        ],
                    ),
                ],
            )
        ],
        node_count=4,
    )
    r = Resolver()
    r.load_ax(7, 9, snap, [])

    ids = _ids(r)
    assert len(ids) == len(set(ids)) == 4, f"编号重复：{ids}"
    labels = {r.resolve(7, 9, i).label for i in ids}
    assert labels == {"主窗口", "保存", "组", "删除"}


def test_same_id_resolves_per_scope():
    """作用域隔离的是「同一个编号在各自窗口里指什么」，不是编号区间本身。"""
    r = Resolver()
    r.load_ax(7, 9, _snap(["窗口9的按钮"]), [])
    r.load_ax(7, 10, _snap(["窗口10的按钮"]), [])

    assert r.resolve(7, 9, "e0").label == "窗口9的按钮"
    assert r.resolve(7, 10, "e0").label == "窗口10的按钮"
    with pytest.raises(ComputerUseError):
        r.resolve(7, 11, "e0")  # 没采集过的窗口


def test_prune_stale_resets_scope_and_numbering():
    """整表过期后作用域连同编号基准一起清掉，避免内存只增不减。"""
    r = Resolver(ttl_sec=10)
    r.load_ax(7, 9, _snap(["a"]), [])
    assert r.prune_stale(now=time.time() + 100) >= 1
    assert (7, 9) not in r._by_scope
    assert (7, 9) not in r._ax_refs
