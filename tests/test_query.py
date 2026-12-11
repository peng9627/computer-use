"""``query`` 定向查找的单测：解析、匹配语义、祖先链保留与截断。

这些用例的共同目标：证明「裁剪输出」不会改变**语义**——
能查到的编号在裁剪前后的含义必须一致，否则模型拿着裁剪后的树去 act
会点到别的东西上（而且不报错，这是最难查的那类问题）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use import query as q  # noqa: E402
from computer_use.types import Role, TreeNode  # noqa: E402


def _tree() -> TreeNode:
    """结构：Window > [Toolbar > Button(保存) , Table > [Row > Cell(abc)]]"""
    return TreeNode(
        element_id="e0",
        role=Role.WINDOW,
        label="文档",
        children=[
            TreeNode(
                element_id="e1",
                role=Role.BUTTON,
                label="保存",
                children=[],
            ),
            TreeNode(
                element_id="e2",
                role=Role.TABLE,
                label="列表",
                children=[
                    TreeNode(
                        element_id="e3",
                        role=Role.ROW,
                        children=[
                            TreeNode(element_id="e4", role=Role.TEXT, label="abc"),
                        ],
                    )
                ],
            ),
        ],
    )


def _ids(roots: list[TreeNode]) -> list[str]:
    out: list[str] = []

    def walk(n: TreeNode) -> None:
        out.append(n.element_id)
        for c in n.children:
            walk(c)

    for r in roots:
        walk(r)
    return out


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------


def test_parse_empty_is_noop():
    assert q.parse(None).is_empty()
    assert q.parse("   ").is_empty()


def test_parse_free_terms_are_anded():
    spec = q.parse("保存 按钮")
    assert spec.terms == ("保存", "按钮")
    assert spec.fields == ()


def test_parse_field_filters_and_quoted_values():
    spec = q.parse('role=button label="保存草稿" value=abc')
    assert spec.fields == (("role", "button"), ("label", "保存草稿"), ("value", "abc"))


def test_parse_bracket_value_allows_spaces():
    """方括号是给模型用的「带空格值」写法：比引号好打，也不和 shell 引号冲突。"""
    assert q.parse("label=[保存 草稿]").fields == (("label", "保存 草稿"),)


def test_parse_unknown_field_falls_back_to_free_term():
    """拼错字段名不能变成「永远空的正则」，只能退化成自由词（宁可多给结果）。"""
    spec = q.parse("colour=red")
    assert spec.fields == ()
    assert spec.terms == ("colour=red",)


# --------------------------------------------------------------------------
# 匹配
# --------------------------------------------------------------------------


def test_query_keeps_ancestor_chain():
    """命中节点的祖先必须保留，否则拿到 e1 也无法知道它在哪个窗口下。"""
    res = q.filter_tree([_tree()], "保存")
    assert _ids(res.roots) == ["e0", "e1"]
    assert res.matched == 1
    assert not res.truncated


def test_query_matches_nested_text_and_keeps_path():
    res = q.filter_tree([_tree()], "abc")
    assert _ids(res.roots) == ["e0", "e2", "e3", "e4"]


def test_query_role_filter_matches_original_ax_role():
    """``role=button`` 既要认对外角色 Button，也要认原始 AXButton。"""
    res = q.filter_tree([_tree()], "role=button")
    assert _ids(res.roots) == ["e0", "e1"]


def test_query_is_case_insensitive():
    assert q.filter_tree([_tree()], "ABC").matched == 1


def test_query_no_hit_returns_empty_roots():
    res = q.filter_tree([_tree()], "不存在的按钮")
    assert res.roots == []
    assert res.matched == 0
    assert res.scanned == 5


def test_empty_query_returns_original_tree_untouched():
    """不传 query 时必须是同一批对象：调用方可能持有别的引用。"""
    tree = _tree()
    res = q.filter_tree([tree], "")
    assert res.roots == [tree]
    assert res.matched == 0 and res.returned == 0


def test_query_does_not_renumber():
    """编号是句柄。重排会让调用方手上的旧编号静默指向别的元素。"""
    res = q.filter_tree([_tree()], "abc")
    assert "e4" in _ids(res.roots)


def test_query_truncates_and_says_so():
    kids = [TreeNode(element_id=f"e{i+1}", role=Role.BUTTON, label="确定") for i in range(80)]
    root = TreeNode(element_id="e0", role=Role.WINDOW, children=kids)
    res = q.filter_tree([root], "确定", limit=10)
    assert res.truncated
    assert res.returned == 10
    assert res.matched == 80, "matched 必须是截断前的真实命中数"


def test_matched_node_keeps_its_own_matching_children():
    """父与子都命中时子节点要留下：模型看「列表」往往也在看「列表里的项」。"""
    root = TreeNode(
        element_id="e0",
        role=Role.TABLE,
        label="待办",
        children=[TreeNode(element_id="e1", role=Role.ROW, label="待办 1")],
    )
    res = q.filter_tree([root], "待办")
    assert _ids(res.roots) == ["e0", "e1"]


# --------------------------------------------------------------------------
# 与工具层对接
# --------------------------------------------------------------------------


def test_apply_query_preserves_full_node_count():
    """``node_count`` 是「这棵树多大」的唯一依据，不能被改成命中数。"""
    from computer_use.mcp_server import _apply_query

    base = {"channel": "ax", "node_count": 5, "roots": []}
    out = _apply_query(base, [_tree()], "保存")
    assert out["node_count"] == 5
    # 树形结构里 e1 是 e0 的孩子，所以根只有 e0，路径带着 e1
    assert [r["id"] for r in out["roots"]] == ["e0"]
    assert out["roots"][0]["children"][0]["id"] == "e1"
    assert out["query"]["matched"] == 1


def test_apply_query_annotates_zero_hits():
    from computer_use.mcp_server import _apply_query

    out = _apply_query({"node_count": 5}, [_tree()], "找不到")
    assert out["roots"] == []
    assert "note" in out["query"], "0 命中必须给出下一步提示，否则模型会以为树是空的"


def test_query_runs_on_vision_channel_is_reported_as_ignored():
    """视觉通道没有树，query 无法生效；静默忽略会让调用方以为筛过了。"""
    from computer_use import mcp_server

    cu = mcp_server.ComputerUse.__new__(mcp_server.ComputerUse)
    out = cu._note_query_ignored({"channel": "vision"}, "保存")
    assert "query_ignored" in out
    assert cu._note_query_ignored({"channel": "vision"}, None) == {"channel": "vision"}


def test_cdp_query_filters_flat_list_without_reparenting(monkeypatch):
    """CDP 节点是扁平列表：筛选只做一层，不能套用树形裁剪。

    扁平列表里没有 children，``returned`` 必须等于 ``matched``——
    如果这里出现 returned > matched，说明误用了树形逻辑把祖先算成了命中。
    """
    from computer_use import mcp_server
    from computer_use.vision import cdp

    _patch_browser(monkeypatch)
    nodes = [
        TreeNode(element_id="", role=Role.BUTTON, label="保存",
                 elements_ref={"backendNodeId": 1, "nodeId": "1"}),
        TreeNode(element_id="", role=Role.BUTTON, label="取消",
                 elements_ref={"backendNodeId": 2, "nodeId": "2"}),
        TreeNode(element_id="", role=Role.TEXT, label="说明文字",
                 elements_ref={"backendNodeId": 3, "nodeId": "3"}),
    ]
    monkeypatch.setattr(cdp, "snapshot_tree",
                        lambda p, tid=None, timeout=8.0: (nodes, {"target_id": "TAB"}))

    out = mcp_server.ComputerUse().get_ui_tree(window_id=9, query="role=button")

    assert out["channel"] == "cdp"
    assert out["node_count"] == 3, "全量节点数不受筛选影响"
    assert [r["label"] for r in out["roots"]] == ["保存", "取消"]
    assert out["query"]["matched"] == out["query"]["returned"] == 2


def test_cdp_query_zero_hits_returns_empty_roots(monkeypatch):
    """CDP 的 0 命中要与 AX 一致：空 roots，但 node_count 仍是全量。"""
    from computer_use import mcp_server
    from computer_use.vision import cdp

    _patch_browser(monkeypatch)
    nodes = [TreeNode(element_id="", role=Role.TEXT, label="说明",
                      elements_ref={"backendNodeId": 3, "nodeId": "3"})]
    monkeypatch.setattr(cdp, "snapshot_tree",
                        lambda p, tid=None, timeout=8.0: (nodes, {"target_id": "TAB"}))

    out = mcp_server.ComputerUse().get_ui_tree(window_id=9, query="找不到")
    assert out["roots"] == []
    assert out["node_count"] == 1


def _patch_browser(monkeypatch) -> None:
    """把窗口层与 CDP 探测都换成替身，让 ``get_ui_tree`` 真的走到 CDP 分支。

    只替 ``snapshot_tree`` 不够：``_pid_is_browser`` 会先查进程的窗口列表，
    真实环境下 pid 77 根本不是 Chrome，直接就跳过了 CDP。

    端口预检与归属认领也不能省：``_try_cdp`` 的契约是「先证明这个页面属于
    这个窗口，再采树」。只假装端口开着，代码会去问真实回环，测试就退化成
    环境测试（本机没开调试端口时整体倒向 AX）。
    """
    from computer_use import windows as win_mod
    from computer_use.types import Rect, WindowInfo
    from computer_use.vision import cdp

    win = WindowInfo(window_id=9, pid=77, app="Google Chrome", title="t",
                     bounds=Rect(0, 0, 800, 600))
    monkeypatch.setattr(win_mod, "get_window", lambda wid: win)
    monkeypatch.setattr(win_mod, "list_windows_by_pid", lambda pid: [win])
    monkeypatch.setattr(cdp, "open_ports", lambda ports=cdp.DEFAULT_PORTS: [9222])
    monkeypatch.setattr(
        cdp, "claim",
        lambda ports, *, pid, bounds, title="", timeout=2.0: (
            9222, {"id": "TAB-1", "title": title, "url": ""}, ""
        ),
    )
