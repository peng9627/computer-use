"""CDP 新增动作（右键 / 双击 / 滚动）与 dispatcher 动作白名单的离线单测。"""

from __future__ import annotations

import json

import pytest

from computer_use import dispatcher as disp_mod
from computer_use import mcp_server as srv
from computer_use.types import (
    ComputerUseError,
    ErrorCode,
    INJECTION_ACTIONS,
    Rect,
    Role,
    Target,
    TreeNode,
    WindowInfo,
)
from computer_use.vision import cdp

from tests.test_cdp import _patch_cdp  # 复用同一套 CDP 替身

_WIN = WindowInfo(
    window_id=9, pid=77, app="Google Chrome", title="t", bounds=Rect(0, 0, 800, 600)
)


@pytest.fixture
def server(tmp_path, monkeypatch):
    """带上 test_cdp 里同样的窗口替身，否则 get_ui_tree 会去枚举真实窗口。"""
    monkeypatch.setattr(srv.win_mod, "get_window", lambda wid: _WIN)
    monkeypatch.setattr(srv.win_mod, "list_windows_by_pid", lambda pid: [_WIN])
    return srv.ComputerUse(screenshot_dir=tmp_path)


def _prep(monkeypatch, role=Role.BUTTON):
    nodes = [TreeNode(element_id="", role=role, label="x",
                      elements_ref={"backendNodeId": 7, "nodeId": "7"})]
    _patch_cdp(monkeypatch, nodes)


def _ws(monkeypatch):
    monkeypatch.setattr(cdp, "list_targets",
                        lambda p, timeout=1.5: [{"id": "TAB-1", "webSocketDebuggerUrl": "ws://x"}])


# --------------------------------------------------------------------------
# INJECTION_ACTIONS 一致性
# --------------------------------------------------------------------------


def test_injection_actions_cover_new_pointer_actions():
    for a in ("right_click", "double_click", "middle_click", "triple_click", "scroll"):
        assert a in INJECTION_ACTIONS


# --------------------------------------------------------------------------
# CDP 动作分发
# --------------------------------------------------------------------------


def test_cdp_right_click(server, monkeypatch):
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    got = {}
    monkeypatch.setattr(cdp, "secondary_click_backend",
                        lambda port, ws, backend, double=False, timeout=8.0:
                        got.update(port=port, backend=backend, double=double))
    out = server.act("c0", "right_click")
    assert out["channel"] == "cdp" and "contextmenu" in out["detail"]
    assert got == {"port": 9222, "backend": 7, "double": False}


def test_cdp_double_click(server, monkeypatch):
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    got = {}
    monkeypatch.setattr(cdp, "secondary_click_backend",
                        lambda port, ws, backend, double=False, timeout=8.0:
                        got.update(double=double))
    out = server.act("c0", "double_click")
    assert "dblclick" in out["detail"]
    assert got["double"] is True


def test_cdp_scroll_parses_direction(server, monkeypatch):
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    got = {}
    monkeypatch.setattr(cdp, "scroll_backend",
                        lambda port, ws, backend, dy, dx=0, timeout=8.0:
                        got.update(dy=dy, dx=dx))
    out = server.act("c0", "scroll", value="down:3")
    assert got == {"dy": 3, "dx": 0}
    assert "dy=3" in out["detail"]


def test_cdp_scroll_default_is_down(server, monkeypatch):
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    got = {}
    monkeypatch.setattr(cdp, "scroll_backend",
                        lambda port, ws, backend, dy, dx=0, timeout=8.0:
                        got.update(dy=dy, dx=dx))
    server.act("c0", "scroll")
    assert got["dy"] == 1


def test_cdp_focus_does_not_click(server, monkeypatch):
    """``act(c0,'focus')`` 必须走 focus_backend，而不是 click_backend。"""
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    seen = []
    monkeypatch.setattr(cdp, "click_backend",
                        lambda *a, **kw: seen.append("click"))
    monkeypatch.setattr(cdp, "focus_backend",
                        lambda *a, **kw: seen.append("focus"))
    out = server.act("c0", "focus")
    assert seen == ["focus"], f"focus 不该点击，实际：{seen}"
    assert "focus" in out["detail"]


def test_cdp_press_still_clicks(server, monkeypatch):
    """press 仍然要走 click（它是「按下按钮」而不是「移焦点」）。"""
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    seen = []
    monkeypatch.setattr(cdp, "click_backend", lambda *a, **kw: seen.append("click"))
    monkeypatch.setattr(cdp, "focus_backend", lambda *a, **kw: seen.append("focus"))
    server.act("c0", "press")
    assert seen == ["click"]


def test_cdp_action_targets_the_recorded_tab(server, monkeypatch):
    """多标签页时，动作必须落到元素所属的那个页面。

    backendNodeId 只在所属页面里有效；若靠「取第一个页面」猜，
    点击会打到另一个标签页的「同号节点」上，而且不会报任何错。
    """
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    # 端口上有两个页面，目标元素在第二个
    monkeypatch.setattr(cdp, "list_targets", lambda p, timeout=1.5: [
        {"id": "TAB-A", "webSocketDebuggerUrl": "ws://A"},
        {"id": "TAB-1", "webSocketDebuggerUrl": "ws://TAB-1"},
    ])
    used = []
    monkeypatch.setattr(cdp, "click_backend",
                        lambda port, ws, backend, **kw: used.append(ws))
    server.act("c0", "click")
    assert used == ["ws://TAB-1"], f"落到了错的页面：{used}"


def test_cdp_action_fails_when_tab_closed(server, monkeypatch):
    """元素所属页面已关闭时，必须报错而不是静默打到别的页面上。"""
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    monkeypatch.setattr(cdp, "list_targets", lambda p, timeout=1.5: [
        {"id": "OTHER", "webSocketDebuggerUrl": "ws://other"},
    ])
    clicked = []
    monkeypatch.setattr(cdp, "click_backend", lambda *a, **kw: clicked.append(1))
    with pytest.raises(ComputerUseError) as ei:
        server.act("c0", "click")
    assert ei.value.code is ErrorCode.WINDOW_NOT_FOUND
    assert clicked == []


def test_cdp_action_without_target_id_is_ambiguous(server, monkeypatch):
    """旧句柄没记录 target_id 且端口上有多个页面时，宁可报错也不猜。"""
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    server._cdp_refs["c0"]["target_id"] = None
    monkeypatch.setattr(cdp, "list_targets", lambda p, timeout=1.5: [
        {"id": "A", "webSocketDebuggerUrl": "ws://A"},
        {"id": "B", "webSocketDebuggerUrl": "ws://B"},
    ])
    with pytest.raises(ComputerUseError) as ei:
        server.act("c0", "click")
    assert ei.value.code is ErrorCode.UNRESOLVABLE


# --------------------------------------------------------------------------
# coordinate dispatcher 的白名单
# --------------------------------------------------------------------------


def _coord_target():
    return Target(
        kind="coord", element_id="v0", role=Role.BUTTON, label="ok",
        bounds=Rect(100, 100, 50, 20), channel="vision",
    )


class _FakeWin:
    def __init__(self):
        self.bounds = Rect(0, 0, 1000, 800)


@pytest.fixture
def fake_world(monkeypatch):
    """让 dispatcher 的三道校验走通，只观察它是否把动作放行到 coords.execute。"""
    monkeypatch.setattr(disp_mod.win_mod, "get_window", lambda wid: _FakeWin())
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: True)
    calls = []
    fake_coords = type(
        "C", (), {
            "execute": staticmethod(
                lambda t, a, v, p: calls.append({"action": a, "value": v}) or
                __import__("computer_use.types", fromlist=["ActionResult"]).ActionResult(
                    ok=True, element_id=t.element_id, action=a, channel="vision"
                )
            )
        }
    )
    monkeypatch.setattr("computer_use.vision.coords.execute", fake_coords.execute)
    return calls


def _dispatch(target, action, value=None):
    d = disp_mod.Dispatcher(resolver=None)
    return d.dispatch(target, pid=1, window_id=9, action=action, value=value)


@pytest.mark.parametrize("action", ["click", "right_click", "double_click", "middle_click", "triple_click", "scroll"])
def test_coord_dispatch_allows_pointer_actions(fake_world, action):
    _dispatch(_coord_target(), action, "down" if action == "scroll" else None)
    assert fake_world[0]["action"] == action


def test_coord_dispatch_rejects_unknown(fake_world):
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_coord_target(), "teleport")
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED
    assert "right_click" in ei.value.hint


def test_risky_still_blocked_for_new_actions(fake_world):
    """新增的指针动作不能绕过危险语义拦截。"""
    t = Target(kind="coord", element_id="v1", role=Role.BUTTON, label="删除文件",
               bounds=Rect(100, 100, 50, 20), channel="vision")
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(t, "double_click")
    assert ei.value.code is ErrorCode.RISKY_BLOCKED


# --------------------------------------------------------------------------
# CDP 新增 backend 的函数体（不连真浏览器，只检查 JS 内容契约）
# --------------------------------------------------------------------------


def _fake_session(monkeypatch, recorder):
    class _S:
        def __init__(self, ws, timeout=8.0):
            pass

        def call(self, method, params=None):
            recorder.append((method, params or {}))
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "obj-1"}}
            return {"result": {"value": "ok"}}

        def close(self):
            pass

    monkeypatch.setattr(cdp, "Session", _S)


def test_secondary_click_uses_contextmenu(monkeypatch):
    rec = []
    _fake_session(monkeypatch, rec)
    cdp.secondary_click_backend(9222, "ws://x", 7, double=False)
    body = next(p["functionDeclaration"] for m, p in rec if m == "Runtime.callFunctionOn")
    assert "contextmenu" in body and "button:2" in body


def test_secondary_click_double_uses_dblclick(monkeypatch):
    rec = []
    _fake_session(monkeypatch, rec)
    cdp.secondary_click_backend(9222, "ws://x", 7, double=True)
    body = next(p["functionDeclaration"] for m, p in rec if m == "Runtime.callFunctionOn")
    assert "dblclick" in body and "detail:2" in body


def test_scroll_backend_uses_scrollby(monkeypatch):
    """函数体必须：回退到父元素、用 instant 滚动、并回读前后位置。

    原实现用两参数 ``scrollBy``。改成 ``scrollTo({behavior:'instant'})`` 是因为
    页面若设了 ``scroll-behavior: smooth``，两参数形式会启动动画，立刻回读只能读到
    起点，把「正在滚」误判成「到边界」。
    """
    rec = []
    _fake_session(monkeypatch, rec)
    cdp.scroll_backend(9222, "ws://x", 7, dy=2)
    body = next(p["functionDeclaration"] for m, p in rec if m == "Runtime.callFunctionOn")
    assert "scrollTo" in body and "behavior:'instant'" in body
    assert "parentElement" in body, "文本节点没有 scrollIntoView，必须回退到父元素"
    assert "before" in body and "after" in body and "moved" in body
    # 只在目标确实看不见时才 scrollIntoView：block:'start' 会把容器拉回顶部，
    # 连续滚动时每次都先归零，永远到不了底（真机实测连滚 11 次没碰到下边界）。
    assert "getBoundingClientRect" in body and "seen" in body
    assert "block:'center'" in body


def test_scroll_backend_raises_at_edge_instead_of_reporting_success(monkeypatch):
    """滚不动时必须报 ``AT_EDGE``，而不是安静地返回。

    真机实测：无障碍树里文本节点的 backendNodeId 指向 ``#text``，对它调
    ``scrollIntoView`` 抛 TypeError 被当成「成功但值为 None」漏过去，
    滚动一动不动却报 ok。这条用例钉住「没位移 ≠ 成功」。
    """
    rec = []
    _fake_session(monkeypatch, rec)

    class _S:
        def __init__(self, ws, timeout=8.0):
            pass

        def call(self, method, params=None):
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "obj-1"}}
            return {"result": {"value": {
                "moved": False, "target": "window",
                "before": [0, 0], "after": [0, 0],
            }}}

        def close(self):
            pass

    monkeypatch.setattr(cdp, "Session", _S)
    with pytest.raises(ComputerUseError) as ei:
        cdp.scroll_backend(9222, "ws://x", 7, dy=3)
    assert ei.value.code is ErrorCode.AT_EDGE


def test_cdp_call_surfaces_js_exception_instead_of_none(monkeypatch):
    """``Session.call`` 必须把 ``exceptionDetails`` 抛出来。

    只判协议层的 ``error`` 会把「被调 JS 抛了异常」读成 ``result.value`` 为
    None 的成功。调用方拿到 None 后会报 ok=true，动作看似完成、实际零效果。
    """
    payload = {
        "id": 1,
        "result": {
            "result": {"type": "object", "subtype": "error",
                       "description": "TypeError: el.scrollIntoView is not a function"},
            "exceptionDetails": {
                "text": "Uncaught",
                "exception": {"description": "TypeError: el.scrollIntoView is not a function"},
            },
        },
    }

    class _WS:
        def send(self, text):
            pass

        def recv(self):
            return json.dumps(payload)

        def close(self):
            pass

    monkeypatch.setattr(cdp, "_WS", lambda url, timeout=5.0: _WS())
    sess = cdp.Session("ws://x")
    with pytest.raises(ComputerUseError) as ei:
        sess.call("Runtime.callFunctionOn", {})
    assert ei.value.code is ErrorCode.INTERNAL
    assert "scrollIntoView" in ei.value.message


def test_scroll_backend_rejects_nothing_but_reports(monkeypatch):
    """滚动不应抛异常，只需发出调用。"""
    rec = []
    _fake_session(monkeypatch, rec)
    cdp.scroll_backend(9222, "ws://x", 7, dy=-1, dx=1)
    assert any(m == "Runtime.callFunctionOn" for m, _ in rec)


# --------------------------------------------------------------------------
# focus 必须与 click 分开：focus 不许改变页面状态
# --------------------------------------------------------------------------


def test_focus_backend_never_clicks(monkeypatch):
    """``focus_backend`` 的函数体里不能出现 ``click`` 调用。

    早期版本 ``act(c0,'focus')`` 走的是 ``click_backend``，元素真的被点了一下。
    focus 只应移焦点：点一下的副作用可能是提交表单、跳转链接、关闭弹窗。
    """
    rec = []
    _fake_session(monkeypatch, rec)
    cdp.focus_backend(9222, "ws://x", 7)
    body = next(p["functionDeclaration"] for m, p in rec if m == "Runtime.callFunctionOn")
    assert ".focus()" in body
    assert ".click()" not in body, f"focus 不得点击元素，实际函数体：{body}"


def test_focus_backend_reports_unfocusable(monkeypatch):
    """不可聚焦的元素要报错，而不是默默什么都不做。"""
    class _S:
        def __init__(self, ws, timeout=8.0):
            pass

        def call(self, method, params=None):
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "obj-1"}}
            return {"result": {"value": "noop"}}

        def close(self):
            pass

    monkeypatch.setattr(cdp, "Session", _S)
    with pytest.raises(ComputerUseError) as ei:
        cdp.focus_backend(9222, "ws://x", 7)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_click_backend_does_not_focus_as_fallback(monkeypatch):
    """click 也不该悄悄退化成 focus：两个动作语义不同，不能互相顶替。"""
    rec = []
    _fake_session(monkeypatch, rec)
    cdp.click_backend(9222, "ws://x", 7)
    body = next(p["functionDeclaration"] for m, p in rec if m == "Runtime.callFunctionOn")
    assert ".click()" in body
    assert ".focus()" not in body, f"click 不得退化为 focus，实际函数体：{body}"


# --------------------------------------------------------------------------
# CDP 动作审计
# --------------------------------------------------------------------------


def _audit_rows():
    from computer_use import audit

    path = audit.audit_path()
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _clear_audit():
    from computer_use import audit

    audit.audit_path().unlink(missing_ok=True)


def test_cdp_action_writes_attempt_and_done(server, monkeypatch):
    """CDP 点击不留痕是审计的漏洞：页面上的按钮被点了，事后无法追溯。"""
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    monkeypatch.setattr(cdp, "click_backend", lambda *a, **kw: None)
    _clear_audit()
    server.act("c0", "click")
    events = [r["event"] for r in _audit_rows() if r.get("element_id") == "c0"]
    assert events == ["attempt", "done"], events


def test_cdp_type_text_redacts_value(server, monkeypatch):
    """移植自 dispatcher 的脱敏规则：审计记「做了什么」，不记「输入了什么」。"""
    _prep(monkeypatch, role=Role.TEXT_FIELD)
    server.get_ui_tree(window_id=9)
    _ws(monkeypatch)
    monkeypatch.setattr(cdp, "type_backend", lambda *a, **kw: None)
    _clear_audit()
    server.act("c0", "type_text", value="hunter2-my-password")
    rows = [r for r in _audit_rows() if r.get("action") == "type_text"]
    assert rows, "type_text 必须留痕"
    attempt = next(r for r in rows if r["event"] == "attempt")
    assert attempt["value"] == "<redacted>"
    # 要从整份日志层面确认：明文绝不能出现在任何一行（包括 done / 异常消息）
    assert "hunter2" not in json.dumps(_audit_rows(), ensure_ascii=False)


def test_cdp_unsupported_action_is_recorded_as_blocked(server, monkeypatch):
    """被拒的动作同样要留痕——「尝试过但被拦下」与「执行成功」同等重要。"""
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    _clear_audit()
    with pytest.raises(ComputerUseError):
        server.act("c0", "drag", value="50,50")
    rows = [r for r in _audit_rows() if r.get("element_id") == "c0"]
    assert [r["event"] for r in rows] == ["attempt", "blocked"]
    assert rows[-1]["error"] == str(ErrorCode.ACTION_UNSUPPORTED)


def test_cdp_stale_handle_is_recorded_as_blocked(server, monkeypatch):
    _prep(monkeypatch)
    server.get_ui_tree(window_id=9)
    server._cdp_refs["c0"]["created_at"] = 0.0
    _clear_audit()
    with pytest.raises(ComputerUseError):
        server.act("c0", "click")
    rows = [r for r in _audit_rows() if r.get("element_id") == "c0"]
    assert rows[-1]["event"] == "blocked"
    assert rows[-1]["error"] == str(ErrorCode.STALE_ELEMENT)


# --------------------------------------------------------------------------
# c* 句柄必须绑定到具体页面：多标签页不许把动作打到错的页面
# --------------------------------------------------------------------------