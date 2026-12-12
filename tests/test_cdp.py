"""CDP 通道的离线验证：扁平节点表还原、角色映射、ID 分配与动作分发。

不连任何浏览器：Session 用替身返回预置的 CDP 响应。
"""

from __future__ import annotations

import sys
import time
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
        #: 几何与比例自洽：真实 Capture 的字段，替身要一并仿真
        self.geometry_ok = True
        self.geometry_note = ""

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
    """HTTP 失败的端口要跳过而不是把整个 discover 弄挂。"""
    def fake(port, timeout=1.5):
        if port == 9223:
            return [{"id": "p", "type": "page", "webSocketDebuggerUrl": "ws://x"}]
        raise ComputerUseError(ErrorCode.UNRESOLVABLE, "nope")

    monkeypatch.setattr(cdp, "_port_open", lambda host, port, timeout=0.15: True)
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


# -- 端口预检：未监听端口不许发 HTTP ------------------------------------------


def test_discover_skips_http_when_port_closed(monkeypatch):
    """端口全关时一次 HTTP 都不能发。

    这是性能回归锁。本机对未监听端口不回收 RST 而是丢 SYN，``urlopen``
    每次都耗满超时：4 个端口 × 2 个回环 × 1.5s ≈ 12s。而浏览器没开调试端口
    是常态，于是**每一次**取树都白等十多秒。修法是先做 TCP 预检（并发）。
    """
    monkeypatch.setattr(cdp, "_port_open", lambda host, port, timeout=0.15: False)

    def boom(*a, **kw):
        raise AssertionError("端口没开就不该发 HTTP")

    monkeypatch.setattr(cdp, "_http_json", boom)

    started = time.perf_counter()
    assert cdp.discover() == []
    assert cdp.open_ports() == []
    assert time.perf_counter() - started < 1.0


def test_open_ports_keeps_input_order(monkeypatch):
    """预检是并发的，但返回顺序必须跟输入一致（``claim`` 靠首个命中）。"""
    monkeypatch.setattr(cdp, "_port_open", lambda host, port, timeout=0.15: port in (9223, 9225))
    assert cdp.open_ports((9222, 9223, 9224, 9225)) == [9223, 9225]


def test_open_ports_strips_ipv6_brackets(monkeypatch):
    """``_LOOPBACKS`` 里的 ``[::1]`` 是给 URL 用的，socket 需要裸地址。"""
    seen = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_create(addr, timeout=None):
        seen.append(addr)
        raise OSError("refused")

    monkeypatch.setattr(cdp.socket, "create_connection", fake_create)
    assert cdp.open_ports((9222,)) == []
    assert sorted(addr for addr, _ in seen) == ["127.0.0.1", "::1"]
    assert all(port == 9222 for _, port in seen)


# -- 节点动作（CDP 侧是「按角色推断」而非实测）------------------------------


@pytest.mark.parametrize(
    "role,props,expect",
    [
        # 按钮：可点、可聚焦，不可输入
        (Role.BUTTON, {}, ("press", "focus")),
        (Role.CHECKBOX, {}, ("press", "focus")),
        (Role.LINK, {}, ("press", "focus")),
        (Role.TAB, {}, ("press", "focus")),
        (Role.MENU_ITEM, {}, ("press", "focus")),
        # 输入框：可聚焦、可输入；**没有 press**（点一下不是它的语义）
        (Role.TEXT_FIELD, {}, ("focus", "type_text")),
        (Role.TEXT_AREA, {}, ("focus", "type_text")),
        # 静态文本：什么都不能做
        (Role.TEXT, {}, ()),
        (Role.ICON, {}, ()),
    ],
)
def test_cdp_actions_by_role(role, props, expect):
    assert cdp._cdp_actions(role, props) == expect


def test_cdp_actions_never_claim_set_value():
    """``set_value`` 不在 ``_CDP_ACTIONS`` 里，报出去就是承诺了一个会退货的动作。"""
    for role in (Role.TEXT_FIELD, Role.TEXT_AREA, Role.DROP_DOWN, Role.BUTTON):
        assert "set_value" not in cdp._cdp_actions(role, {})


def test_cdp_actions_respect_disabled():
    """禁用控件点了也没反应：报动作只会让模型白白重试。"""
    assert cdp._cdp_actions(Role.BUTTON, {"disabled": True}) == ()
    assert cdp._cdp_actions(Role.TEXT_FIELD, {"disabled": True}) == ()


def test_cdp_actions_respect_readonly_for_typing():
    """只读字段仍可聚焦，但写入不会生效——只报 focus。"""
    assert cdp._cdp_actions(Role.TEXT_FIELD, {"readonly": True}) == ("focus",)


def test_cdp_actions_focusable_property_wins_over_role():
    """``focusable`` 属性在时以它为准：``div[tabindex]`` 不是按钮但确实可聚焦。"""
    assert "focus" in cdp._cdp_actions(Role.UNKNOWN, {"focusable": True})
    # 反向：角色像按钮但浏览器明确说不可聚焦（如藏在 display:none 里）
    assert cdp._cdp_actions(Role.BUTTON, {"focusable": False}) == ("press",)


def test_cdp_actions_drop_down_gets_no_typing():
    """``<select>`` 不吃「设 value + 派发 input」，不能报 ``type_text``。"""
    acts = cdp._cdp_actions(Role.DROP_DOWN, {})
    assert "type_text" not in acts


@pytest.mark.parametrize(
    "role,name,props,expect",
    [
        ("button", "确定", (), ["press", "focus"]),
        ("textbox", "q", [], ["focus", "type_text"]),
        ("textbox", "q", [("readonly", True)], ["focus"]),
        ("StaticText", "说明", [], None),
    ],
)
def test_nodes_to_tree_emits_actions(role, name, props, expect):
    """树节点必须带 ``actions``（而非只置 ``has_action``），否则模型仍靠猜。"""
    nodes = _nodes_to_tree_fixture(role, name, props)
    root, _ = cdp._nodes_to_tree(nodes, None, 1.0)
    node = root.children[0]
    if expect is None:
        assert node.actions == () and node.has_action is False
        assert "actions" not in node.to_dict()
    else:
        assert list(node.actions) == expect
        assert node.has_action is True
        assert node.to_dict()["actions"] == expect


def _nodes_to_tree_fixture(role, name, props):
    return [
        _n("1", "RootWebArea", children=["2"]),
        _n("2", role, name, backend=7, props=props),
    ]


# -- 归属判定：不同窗口不能互相认领 ----------------------------------------


def test_same_window_accepts_scaled_bounds():
    """CDP 报 DIP、``windows.py`` 报物理像素，150% 缩放下必须仍能认出同一窗口。"""
    cdp_box = Rect(10, 10, 945, 1020)
    physical = Rect(15, 15, 1417.5, 1530)
    assert cdp._same_window(cdp_box, physical) is True


def test_same_window_rejects_equal_size_at_other_position():
    """同尺寸但位置不同就是两个窗口：只比尺寸会把并排的两个窗口当成一个。"""
    cdp_box = Rect(10, 10, 945, 1020)
    other = Rect(1000, 10, 945, 1020)
    assert cdp._same_window(cdp_box, other) is False


def test_same_window_rejects_nonuniform_scaling():
    """宽高缩放系数不一致就不可能是同一个窗口（DIP → 物理像素必然等比）。"""
    assert cdp._same_window(Rect(0, 0, 945, 1020), Rect(0, 0, 945, 2040)) is False


def test_claim_rejects_single_target_when_owner_unknown(monkeypatch):
    """端口归属读不到时，「只有一个页面」不得当成归属证明。

    未证伪不等于已证实：端点可能是别人的，那唯一一页也是别人的。
    """
    monkeypatch.setattr(cdp, "port_owner_pid", lambda port, timeout=2.0: None)
    monkeypatch.setattr(cdp, "list_targets", lambda port, timeout=1.5: [
        {"id": "ONLY", "title": "X", "webSocketDebuggerUrl": "ws://x"}
    ])
    port, target, why = cdp.claim((9222,), pid=77, bounds=Rect(0, 0, 800, 600))
    assert (port, target) == (None, None)
    assert "归属" in why


def test_claim_accepts_single_target_when_owner_matches(monkeypatch):
    """端点已确认属于本 pid，则唯一页面就是本窗口的（省掉一次边界比对）。"""
    monkeypatch.setattr(cdp, "port_owner_pid", lambda port, timeout=2.0: 77)
    monkeypatch.setattr(cdp, "list_targets", lambda port, timeout=1.5: [
        {"id": "ONLY", "title": "X", "webSocketDebuggerUrl": "ws://x"}
    ])
    monkeypatch.setattr(cdp, "version_info", lambda *a, **kw: pytest.fail("owner 已确认时不该再连 browser 端点"))
    port, target, _ = cdp.claim((9222,), pid=77, bounds=Rect(0, 0, 800, 600))
    assert port == 9222 and target["id"] == "ONLY"


def test_claim_refuses_port_owned_by_other_pid(monkeypatch):
    """端口通了但属于别的进程：不能认领。这就是跨窗口串树的根因。"""
    monkeypatch.setattr(cdp, "port_owner_pid", lambda port, timeout=2.0: 999)

    def boom(*a, **kw):
        raise AssertionError("归属已否，不该去读 target")

    monkeypatch.setattr(cdp, "list_targets", boom)
    port, target, why = cdp.claim((9222,), pid=77, bounds=Rect(0, 0, 800, 600))
    assert (port, target) == (None, None)
    assert "999" in why


def test_claim_rejects_target_outside_window(monkeypatch):
    """同一进程但页面在另一个窗口里：边界对不上就不认领。"""
    monkeypatch.setattr(cdp, "port_owner_pid", lambda port, timeout=2.0: 77)
    monkeypatch.setattr(cdp, "list_targets", lambda port, timeout=1.5: [
        {"id": "A", "title": "Example Domain", "webSocketDebuggerUrl": "ws://a"},
        {"id": "B", "title": "Other", "webSocketDebuggerUrl": "ws://b"},
    ])

    class _Sess:
        def __init__(self, *a, **kw):
            pass

        def call(self, method, params=None):
            assert method == "Browser.getWindowForTarget"
            return {"bounds": {"left": 2000, "top": 0, "width": 800, "height": 600}}

        def close(self):
            pass

    monkeypatch.setattr(cdp, "version_info", lambda port, timeout=1.5: {"webSocketDebuggerUrl": "ws://b"})
    monkeypatch.setattr(cdp, "Session", _Sess)
    port, target, why = cdp.claim((9222,), pid=77, bounds=Rect(0, 0, 800, 600), title="Example")
    assert (port, target) == (None, None)
    assert "边界" in why or "位置" in why


def test_claim_matches_window_by_bounds(monkeypatch):
    """两个页面在同一进程的不同窗口：按边界选出属于本窗口的那个。"""
    monkeypatch.setattr(cdp, "port_owner_pid", lambda port, timeout=2.0: 77)
    monkeypatch.setattr(cdp, "list_targets", lambda port, timeout=1.5: [
        {"id": "A", "title": "A", "webSocketDebuggerUrl": "ws://a"},
        {"id": "B", "title": "B", "webSocketDebuggerUrl": "ws://b"},
    ])
    boxes = {
        "A": {"left": 2000, "top": 0, "width": 800, "height": 600},
        "B": {"left": 0, "top": 0, "width": 800, "height": 600},
    }

    class _Sess:
        def __init__(self, *a, **kw):
            pass

        def call(self, method, params=None):
            return {"bounds": boxes[params["targetId"]]}

        def close(self):
            pass

    monkeypatch.setattr(cdp, "version_info", lambda port, timeout=1.5: {"webSocketDebuggerUrl": "ws://b"})
    monkeypatch.setattr(cdp, "Session", _Sess)
    port, target, _ = cdp.claim((9222,), pid=77, bounds=Rect(0, 0, 800, 600))
    assert port == 9222 and target["id"] == "B"


# -- mcp_server 集成 --------------------------------------------------------


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setattr(win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(win_mod, "list_windows_by_pid", lambda pid: [WIN])
    return srv.ComputerUse()


def test_unclaimed_port_never_overwrites_window_identity(server, monkeypatch):
    """CDP 认领不到时不得覆写 ``window_id`` / ``pid``，且要落入 UIA。

    这是串树缺陷的回归锁：人前的代码只要端口开着就拉树，再把本窗口的
    ``window_id``/``pid`` 覆写到结果上，于是别人的 DOM 拿到了本窗口的身份证。
    证据是：结果的 pid 与目标窗口一致，树内容却是另一个浏览器的页面。
    """
    monkeypatch.setattr(cdp, "open_ports", lambda ports=cdp.DEFAULT_PORTS: [9222])
    monkeypatch.setattr(
        cdp, "claim",
        lambda ports, *, pid, bounds, title="", timeout=2.0: (
            None, None, "9222: 属于进程 999，不是本窗口的"
        ),
    )
    monkeypatch.setattr(
        cdp, "snapshot_tree",
        lambda *a, **kw: pytest.fail("归属未确认就不得采树"),
    )
    monkeypatch.setattr(srv.plat, "can_uia", lambda: True)
    snap = TreeSnapshot(
        channel="uia", roots=[TreeNode(element_id="e0", role=Role.WINDOW, label="真本窗口")],
        node_count=1,
    )
    monkeypatch.setattr(srv, "refresh_uia", lambda *a, **kw: snap)

    cu = srv.ComputerUse()
    out = cu.get_ui_tree(window_id=9)
    assert out["channel"] == "uia"
    assert out["pid"] == 77 and out["window_id"] == 9
    assert out["roots"][0]["label"] == "真本窗口"
    assert "999" in (cu._cdp_reason or "")


def _patch_cdp(monkeypatch, nodes, port=9222, target_id="TAB-1", owner_pid=None):
    """把 CDP 通道的三道门全部换成替身：端口预检 → 归属认领 → 采集。

    认领这一步不能省：``_try_cdp`` 现在的契约是「先证明这个页面属于这个窗口，
    再采树」。替身若只假装端口开着，代码会去问真实回环，测试就变成了
    环境测试（本机没开调试端口时整体倒向 AX）。
    """
    monkeypatch.setattr(cdp, "open_ports", lambda ports=cdp.DEFAULT_PORTS: [port])
    monkeypatch.setattr(
        cdp, "claim",
        lambda ports, *, pid, bounds, title="", timeout=2.0: (
            port, {"id": target_id, "title": title, "url": ""}, ""
        ),
    )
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
    monkeypatch.setattr(cdp, "open_ports", lambda ports=cdp.DEFAULT_PORTS: [])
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

    monkeypatch.setattr(cdp, "open_ports", boom)
    monkeypatch.setattr(srv.permissions, "require_accessibility",
                        lambda: (_ for _ in ()).throw(
                            ComputerUseError(ErrorCode.PERMISSION_DENIED, "no ax")))
    # 走到视觉降级即证明没探 CDP（截图同样用替身）
    fake = _FakeCap()
    monkeypatch.setattr(srv.vision_capture, "capture_window",
                        lambda wid, d, **kw: fake)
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
    # 不 patch list_targets 会打真实网络：本机恰好开着调试端口时行为就变依赖环境
    monkeypatch.setattr(cdp, "list_targets", lambda p, timeout=1.5: [
        {"id": "TAB-1", "webSocketDebuggerUrl": "ws://x"}
    ])
    with pytest.raises(ComputerUseError) as ei:
        server.act("c0", "type_text")
    assert ei.value.code is ErrorCode.UNRESOLVABLE
