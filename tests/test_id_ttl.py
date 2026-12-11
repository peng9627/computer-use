"""元素句柄生命周期的离线单测：TTL 过期、句柄表清理、ID 形态识别。

背景：`e*`/`v*` 由 `Resolver` 判过期，而 `c*` 走 DOM 句柄表，完全绕开 resolver。
如果不在 `ComputerUse` 里单独判，`guidance` 对外承诺的「30 秒过期」对 CDP 就是空话，
并且 `_id_scope` / `_cdp_refs` 会随每次取树无限增长。
"""

from __future__ import annotations

import pytest

from computer_use import mcp_server as srv
from computer_use.types import (
    ComputerUseError,
    ErrorCode,
    Rect,
    Role,
    TreeSnapshot,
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
    monkeypatch.setattr(srv.win_mod, "get_window", lambda wid: _WIN)
    monkeypatch.setattr(srv.win_mod, "list_windows_by_pid", lambda pid: [_WIN])
    return srv.ComputerUse(screenshot_dir=tmp_path)


@pytest.fixture
def clock(monkeypatch):
    """可拨动的时钟：只改 mcp_server 里看到的 time.time。"""

    class _Clock:
        now = 1_000.0

        def __call__(self):
            return self.now

        def advance(self, sec):
            self.now += sec

    c = _Clock()
    monkeypatch.setattr(srv.time, "time", c)
    return c


def _cdp_tree(monkeypatch, server):
    nodes = [TreeNode(element_id="", role=Role.BUTTON, label="搜索",
                      elements_ref={"backendNodeId": 11, "nodeId": "2"})]
    _patch_cdp(monkeypatch, nodes)
    out = server.get_ui_tree(window_id=9)
    assert out["channel"] == "cdp"
    return out["roots"][0]["id"]


# --------------------------------------------------------------------------
# c* 的 TTL
# --------------------------------------------------------------------------


def test_cdp_handle_expires_after_ttl(server, monkeypatch, clock):
    eid = _cdp_tree(monkeypatch, server)
    clock.advance(srv.ID_TTL_SEC + 1)
    with pytest.raises(ComputerUseError) as ei:
        server.act(eid, "press")
    assert ei.value.code == ErrorCode.STALE_ELEMENT
    assert "30" in ei.value.message


def test_cdp_handle_still_works_within_ttl(server, monkeypatch, clock):
    eid = _cdp_tree(monkeypatch, server)
    clock.advance(srv.ID_TTL_SEC - 5)
    monkeypatch.setattr(cdp, "list_targets", lambda p, timeout=1.5: [
        {"id": "TAB-1", "webSocketDebuggerUrl": "ws://x"}
    ])
    monkeypatch.setattr(cdp, "click_backend", lambda *a, **kw: None)
    assert server.act(eid, "press")["ok"] is True


def test_expired_cdp_handle_is_dropped_not_retried(server, monkeypatch, clock):
    """过期句柄要从表里删掉：留着它，下一次同号 ID 复用时会串到旧句柄。"""
    eid = _cdp_tree(monkeypatch, server)
    clock.advance(srv.ID_TTL_SEC + 1)
    with pytest.raises(ComputerUseError):
        server.act(eid, "press")
    assert eid not in server._cdp_refs


def test_missing_cdp_handle_reports_stale_not_unresolvable(server):
    """c* 已从表里消失时，不能报「pid 与 window_id 至少提供一个」。"""
    with pytest.raises(ComputerUseError) as ei:
        server.act("c99", "press")
    assert ei.value.code == ErrorCode.STALE_ELEMENT
    assert "get_ui_tree" in (ei.value.hint or "")


# --------------------------------------------------------------------------
# e* / v* 的过期提示
# --------------------------------------------------------------------------


def test_missing_ax_id_reports_stale_when_no_scope_given(server):
    """e* 形态的 ID 查不到绑定时，应指向「快照过期」而不是「参数没给全」。"""
    with pytest.raises(ComputerUseError) as ei:
        server.act("e42", "press")
    assert ei.value.code == ErrorCode.STALE_ELEMENT


def test_non_id_string_without_scope_still_reports_unresolvable(server):
    """不像 ID 的输入保持原来的 UNRESOLVABLE：那是真的参数问题。"""
    with pytest.raises(ComputerUseError) as ei:
        server.act("搜索按钮", "press")
    assert ei.value.code == ErrorCode.UNRESOLVABLE


def test_id_pattern_shapes():
    assert srv._looks_like_id("e0")
    assert srv._looks_like_id("v12")
    assert srv._looks_like_id("c7")
    assert not srv._looks_like_id("e")
    assert not srv._looks_like_id("x1")
    assert not srv._looks_like_id("c-1")


# --------------------------------------------------------------------------
# 表清理
# --------------------------------------------------------------------------


def test_prune_ids_drops_expired_scope_and_cdp(server, monkeypatch, clock):
    # 先塞一个 AX 采集结果 + 一个 CDP 句柄
    monkeypatch.setattr(srv.permissions, "require_accessibility", lambda: None)
    snap = TreeSnapshot(
        channel="ax",
        roots=[TreeNode(element_id="e0", role=Role.WINDOW)],
        node_count=8,
    )
    monkeypatch.setattr(srv, "refresh_ax", lambda *a, **kw: snap)
    monkeypatch.setattr("computer_use.ax.provider.is_empty_tree", lambda s: False)
    monkeypatch.setattr("computer_use.ax.provider.is_too_sparse", lambda s: False)
    server.get_ui_tree(window_id=9)
    assert "e0" in server._id_scope

    _cdp_tree(monkeypatch, server)
    assert server._cdp_refs

    clock.advance(srv.ID_TTL_SEC + 1)
    server._prune_ids()
    assert "e0" not in server._id_scope
    assert server._cdp_refs == {}


def test_prune_ids_keeps_fresh_entries(server, monkeypatch, clock):
    eid = _cdp_tree(monkeypatch, server)
    clock.advance(srv.ID_TTL_SEC - 5)
    server._prune_ids()
    assert eid in server._cdp_refs


def test_act_prunes_even_in_pure_cdp_session(server, monkeypatch, clock):
    """纯 CDP 会话不会走 `_bind`，所以 `act` 自己也要清理。

    否则长时间运行的浏览器自动化里，`_id_scope` / `_cdp_refs` 只增不减。
    """
    fresh = _cdp_tree(monkeypatch, server)
    # 手工塞一条早已过期的绑定（模拟上次会话遗留）
    server._id_scope["e0"] = ((77, 9), 0.0)
    monkeypatch.setattr(cdp, "list_targets", lambda p, timeout=1.5: [
        {"id": "TAB-1", "webSocketDebuggerUrl": "ws://x"}
    ])
    monkeypatch.setattr(cdp, "click_backend", lambda *a, **kw: None)
    server.act(fresh, "press")
    assert "e0" not in server._id_scope


def test_resolver_prune_stale_clears_whole_scope():
    """整表过期时要连作用域一起清掉，否则「从没采集过」和「全过期」不可区分。"""
    import time as _time

    from computer_use.resolver import Resolver

    r = Resolver(ttl_sec=10)
    r.register_coord(7, 9, [("v0", Role.BUTTON, "x", Rect(0, 0, 1, 1), 0.9)])
    assert r.prune_stale(now=_time.time() + 100) == 1
    assert (7, 9) not in r._by_scope
    assert (7, 9) not in r._ax_refs
