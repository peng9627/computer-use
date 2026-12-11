"""CDP 通道的离线验证：扁平节点表还原、角色映射、ID 分配与动作分发。

不连任何浏览器：Session 用替身返回预置的 CDP 响应。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use import mcp_server as srv  # noqa: E402
from computer_use import windows as win_mod  # noqa: E402
from computer_use.types import (  # noqa: E402
    ComputerUseError,
    ErrorCode,
    Rect,
    Role,
    TreeSnapshot,
    TreeNode,
    WindowInfo,
)
from computer_use.vision import cdp  # noqa: E402

WIN = WindowInfo(window_id=9, pid=77, app="Google Chrome", title="t", bounds=Rect(0, 0, 800, 600))


class _FakeCap:
    """截图替身：只提供降级路径需要的字段。"""

    def __init__(self, window: WindowInfo = WIN, scale: float = 2.0):
        self.window = window
        self.scale = scale
        self.pixel_width = int(window.bounds.width * scale)
        self.pixel_height = int(window.bounds.height * scale)
        #: 真实 Capture 一定有 path（视觉降级靠它把图交给 MCP Image）
        self.path = Path("/dev/null")

    def pixel_to_logical(self, x, y):
        from computer_use.types import Point

        return Point(self.window.bounds.x + x / self.scale,
                     self.window.bounds.y + y / self.scale)

    def to_dict(self):
        return {"path": "/dev/null", "scale": self.scale}


def _n(node_id, role, name="", children=(), backend=None, props=()):
    return {
        "nodeId": node_id,
        "role": {"value": role},
        "name": {"value": name},
        "childIds": list(children),
        "backendDOMNodeId": backend,
        "properties": [{"name": k, "value": {"value": v}} for k, v in props],
    }


# -- 角色映射 ---------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("button", Role.BUTTON),
        ("textbox", Role.TEXT_FIELD),
        ("searchbox", Role.TEXT_FIELD),
        ("combobox", Role.DROP_DOWN),
        ("link", Role.LINK),
        ("RootWebArea", Role.WEB_AREA),
        ("StaticText", Role.TEXT),
        ("gridcell", Role.CELL),
        ("definitely-not-a-role", Role.UNKNOWN),
    ],
)
def test_cdp_role_map(raw, expect):
    role, real = cdp._cdp_role({"role": {"value": raw}})
    assert role is expect and real == raw


def test_label_prefers_name_then_value():
    assert cdp._label_of({"name": {"value": "搜索"}, "value": {"value": "x"}}) == "搜索"
    assert cdp._label_of({"name": {"value": ""}, "value": {"value": "x"}}) == "x"
    assert cdp._label_of({}) == ""


# -- 扁平表 → 树 -------------------------------------------------------------


def test_nodes_to_tree_rebuilds_hierarchy():
    """CDP 的节点表不保证顺序，必须靠 childIds 还原，不能假设父子相邻。"""
    nodes = [
        _n("3", "button", "确定", backend=33),
        _n("1", "RootWebArea", "页面", children=["2"]),
        _n("2", "generic", children=["3"]),
    ]
    root, index = cdp._nodes_to_tree(nodes, None, 1.0)
    assert root.real_role == "RootWebArea"
    assert len(root.children) == 1
    assert root.children[0].children[0].label == "确定"
    assert set(index) == {"1", "2", "3"}


def test_nodes_to_tree_carries_properties():
    nodes = [
        _n("1", "RootWebArea", children=["2"]),
        _n("2", "textbox", "q", backend=7,
           props=[("focused", True), ("disabled", True), ("value", "abc")]),
    ]
    root, _ = cdp._nodes_to_tree(nodes, None, 1.0)
    box = root.children[0]
    assert box.focused is True
    assert box.enabled is False
    assert box.value == "abc"


def test_nodes_to_tree_keeps_backend_ref():
    nodes = [_n("1", "RootWebArea", children=["2"]), _n("2", "button", "go", backend=42)]
    root, _ = cdp._nodes_to_tree(nodes, None, 1.0)
    assert root.children[0].elements_ref == {"backendNodeId": 42, "nodeId": "2"}


def test_apply_boxes_backfills_tree():
    nodes = [_n("1", "RootWebArea", children=["2"]), _n("2", "button", "go", backend=42)]
    root, index = cdp._nodes_to_tree(nodes, None, 1.0)
    index["2"]["_rect"] = Rect(10, 20, 30, 40)
    cdp._apply_boxes(root, index)
    assert root.children[0].bounds == Rect(10, 20, 30, 40)


def test_flatten_drops_web_area_root_and_children():
    root = TreeNode(element_id="", role=Role.WEB_AREA)
    a = TreeNode(element_id="", role=Role.BUTTON, label="a")
    b = TreeNode(element_id="", role=Role.LINK, label="b")
    a.children.append(b)
    root.children.append(a)
    out: list[TreeNode] = []
    cdp._flatten(root, out)
    # 扁平化后无嵌套，且 WebArea 根本身不输出
    assert [n.label for n in out] == ["a", "b"]
    assert a.children == []


# -- 端口探测 ---------------------------------------------------------------


def test_list_targets_wraps_connection_error(monkeypatch):
    def boom(*a, **kw):
        raise OSError("connection refused")

    monkeypatch.setattr(cdp, "_http_json", boom)
    with pytest.raises(ComputerUseError) as ei:
        cdp.list_targets(9222)
    assert ei.value.code is ErrorCode.UNRESOLVABLE
    assert "--remote-debugging-port" in (ei.value.hint or "")


def test_list_targets_filters_non_page(monkeypatch):
    monkeypatch.setattr(
        cdp, "_http_json",
        lambda url, timeout=1.5: [
            {"type": "page", "id": "p1", "webSocketDebuggerUrl": "ws://x/1"},
            {"type": "service_worker", "id": "s1", "webSocketDebuggerUrl": "ws://x/2"},
            {"type": "page", "id": "p2"},
        ],
    )
    got = cdp.list_targets(9222)
    assert [t["id"] for t in got] == ["p1"]


def test_discover_skips_dead_ports(monkeypatch):
    def fake(port, timeout=1.5):
        if port == 9223:
            return [{"id": "p", "type": "page", "webSocketDebuggerUrl": "ws://x"}]
        raise ComputerUseError(ErrorCode.UNRESOLVABLE, "nope")

    monkeypatch.setattr(cdp, "list_targets", fake)
    found = cdp.discover((9222, 9223, 9224))
    assert [t["port"] for t in found] == [9223]


def test_available_reports_ports(monkeypatch):
    monkeypatch.setattr(
        cdp, "discover",
        lambda ports=cdp.DEFAULT_PORTS: [
            {"port": 9222, "id": "a", "title": "T", "url": "u"},
            {"port": 9223, "id": "b", "title": "T2", "url": "u2"},
        ],
    )
    got = cdp.available()
    assert got["available"] is True and got["ports"] == [9222, 9223]
    assert len(got["targets"]) == 2


# -- mcp_server 集成 --------------------------------------------------------


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setattr(win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(win_mod, "list_windows_by_pid", lambda pid: [WIN])
    return srv.ComputerUse()


def _patch_cdp(monkeypatch, nodes, port=9222, target_id="TAB-1"):
    monkeypatch.setattr(cdp, "available", lambda ports=cdp.DEFAULT_PORTS: {
        "available": True, "ports": [port], "targets": [],
    })
    monkeypatch.setattr(
        cdp, "snapshot_tree",
        lambda p, tid=None, timeout=8.0: (
            nodes, {"port": p, "node_count": len(nodes), "target_id": target_id}
        ),
    )


def test_get_ui_tree_prefers_cdp_for_browser(server, monkeypatch):
    nodes = [
        TreeNode(element_id="", role=Role.BUTTON, label="搜索",
                 elements_ref={"backendNodeId": 11, "nodeId": "2"}),
    ]
    _patch_cdp(monkeypatch, nodes)
    out = server.get_ui_tree(window_id=9)
    assert out["channel"] == "cdp"
    assert out["roots"][0]["id"] == "c0"


def test_cdp_ids_only_for_actionable_roles(server, monkeypatch):
    nodes = [
        TreeNode(element_id="", role=Role.TEXT, label="纯文本",
                 elements_ref={"backendNodeId": 1, "nodeId": "1"}),
        TreeNode(element_id="", role=Role.BUTTON, label="按钮",
                 elements_ref={"backendNodeId": 2, "nodeId": "2"}),
    ]
    _patch_cdp(monkeypatch, nodes)
    out = server.get_ui_tree(window_id=9)
    ids = [r.get("id") for r in out["roots"]]
    assert ids == ["", "c0"]


def test_cdp_unavailable_falls_back_to_ax(server, monkeypatch):
    """浏览器没开调试端口：CDP 返回 None，应静默回到 AX 而不是报错。"""
    monkeypatch.setattr(cdp, "available", lambda ports=cdp.DEFAULT_PORTS: {
        "available": False, "ports": [], "targets": [],
    })
    monkeypatch.setattr(srv.permissions, "require_accessibility", lambda: None)
    snap = TreeSnapshot(channel="ax", roots=[TreeNode(element_id="e0", role=Role.WINDOW)],
                        node_count=8)
    monkeypatch.setattr(srv, "refresh_ax", lambda *a, **kw: snap)
    monkeypatch.setattr("computer_use.ax.provider.is_empty_tree", lambda s: False)
    monkeypatch.setattr("computer_use.ax.provider.is_too_sparse", lambda s: False)
    out = server.get_ui_tree(window_id=9)
    assert out["channel"] == "ax"


def test_non_browser_pid_never_probes_cdp(server, monkeypatch):
    monkeypatch.setattr(win_mod, "list_windows_by_pid",
                        lambda pid: [WindowInfo(9, pid, "TextEdit", "t", Rect(0, 0, 1, 1))])

    def boom(*a, **kw):
        raise AssertionError("非浏览器进程不应探测 CDP")

    monkeypatch.setattr(cdp, "available", boom)
    monkeypatch.setattr(srv.permissions, "require_accessibility",
                        lambda: (_ for _ in ()).throw(
                            ComputerUseError(ErrorCode.PERMISSION_DENIED, "no ax")))
    # 走到视觉降级即证明没探 CDP（截图同样用替身）
    fake = _FakeCap()
    monkeypatch.setattr(srv.vision_capture, "capture_window",
                        lambda wid, d, fmt="png": fake)
    monkeypatch.setattr(srv.vision_capture, "verify_scale", lambda cap: (True, "ok"))
    out = server.get_ui_tree(window_id=9)
    assert out["degraded_reason"] == str(ErrorCode.PERMISSION_DENIED)


def test_cdp_act_click(server, monkeypatch):
    nodes = [TreeNode(element_id="", role=Role.BUTTON, label="按钮",
                      elements_ref={"backendNodeId": 2, "nodeId": "2"})]
    _patch_cdp(monkeypatch, nodes)
    server.get_ui_tree(window_id=9)
    calls = []
    monkeypatch.setattr(cdp, "list_targets",
                        lambda p, timeout=1.5: [{"id": "TAB-1", "webSocketDebuggerUrl": "ws://x"}])
    monkeypatch.setattr(cdp, "click_backend",
                        lambda port, ws, backend, timeout=8.0: calls.append((port, backend)))
    out = server.act("c0", "click")
    assert out["channel"] == "cdp" and out["ok"] is True
    assert calls == [(9222, 2)]


def test_cdp_act_type_text(server, monkeypatch):
    nodes = [TreeNode(element_id="", role=Role.TEXT_FIELD, label="搜索",
                      elements_ref={"backendNodeId": 5, "nodeId": "5"})]
    _patch_cdp(monkeypatch, nodes)
    server.get_ui_tree(window_id=9)
    got = {}
    monkeypatch.setattr(cdp, "list_targets",
                        lambda p, timeout=1.5: [{"id": "TAB-1", "webSocketDebuggerUrl": "ws://x"}])
    monkeypatch.setattr(cdp, "type_backend",
                        lambda port, ws, backend, text, timeout=8.0: got.update(
                            port=port, backend=backend, text=text))
    out = server.act("c0", "type_text", value="hello")
    assert out["ok"] is True
    assert got == {"port": 9222, "backend": 5, "text": "hello"}


def test_cdp_act_unsupported_action(server, monkeypatch):
    nodes = [TreeNode(element_id="", role=Role.BUTTON, label="b",
                      elements_ref={"backendNodeId": 2, "nodeId": "2"})]
    _patch_cdp(monkeypatch, nodes)
    server.get_ui_tree(window_id=9)
    monkeypatch.setattr(cdp, "list_targets",
                        lambda p, timeout=1.5: [{"id": "TAB-1", "webSocketDebuggerUrl": "ws://x"}])
    with pytest.raises(ComputerUseError) as ei:
        server.act("c0", "set_value", value="x")
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_cdp_act_type_text_requires_value(server, monkeypatch):
    nodes = [TreeNode(element_id="", role=Role.TEXT_FIELD, label="t",
                      elements_ref={"backendNodeId": 2, "nodeId": "2"})]
    _patch_cdp(monkeypatch, nodes)
    server.get_ui_tree(window_id=9)
    with pytest.raises(ComputerUseError) as ei:
        server.act("c0", "type_text")
    assert ei.value.code is ErrorCode.UNRESOLVABLE
