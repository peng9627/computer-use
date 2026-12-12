"""树采集预算（max_nodes / max_depth / text_limit）与截断原因的单测。

预算的意义是让调用方按场景收紧输出，而**默认值必须与历史行为一致**——
所以这里既锁「传参生效」，也锁「不传参时用的就是模块常量」。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use.ax import provider  # noqa: E402
from computer_use.ax.provider import _Builder  # noqa: E402
from computer_use.resolver import Resolver, refresh_ax  # noqa: E402
from computer_use.types import Role, TreeSnapshot, TreeNode  # noqa: E402
from computer_use.uia import win as uia_win  # noqa: E402


def _full(role: Role, real: str, label: str = "", value=None, children=()) -> TreeNode:
    n = TreeNode(element_id="", role=role, label=label, value=value)
    n.real_role = real
    n.children = list(children)
    return n


def _window_with_buttons(n: int) -> TreeNode:
    kids = [_full(Role.BUTTON, "AXButton", label=f"b{i}") for i in range(n)]
    return _full(Role.WINDOW, "AXWindow", label="W", children=kids)


# ---------------------------------------------------------------------------
# 默认值 = 历史行为
# ---------------------------------------------------------------------------


def test_default_budget_matches_module_constants():
    b = _Builder()
    assert b.max_depth == provider.MAX_DEPTH
    assert b.max_nodes == provider.MAX_NODES
    # 不传 text_limit 就不截文本：旧输出里 AX 值本来没有上限，
    # 换默认等于给所有调用方悄悄改了返回值。
    assert b.text_limit is None


def test_default_budget_does_not_truncate_small_tree():
    b = _Builder()
    roots = b.select(_window_with_buttons(3))
    assert b.truncated is False
    assert b.truncate_reason == ""
    assert len(roots[0].children) == 3


# ---------------------------------------------------------------------------
# max_nodes
# ---------------------------------------------------------------------------


def test_max_nodes_budget_is_honored():
    b = _Builder(max_nodes=5)
    b.select(_window_with_buttons(20))
    assert b.truncated is True
    assert b.count <= 5
    assert "max_nodes=5" in b.truncate_reason


def test_max_nodes_reason_names_the_parameter_not_the_limit_only():
    """只给原因不写参数名时，调用方分不清该调 depth 还是 nodes。"""
    b = _Builder(max_nodes=2)
    b.select(_window_with_buttons(10))
    assert b.truncate_reason == "max_nodes=2 已满"


# ---------------------------------------------------------------------------
# max_depth
# ---------------------------------------------------------------------------


def test_max_depth_budget_is_honored_and_explained():
    b = _Builder(max_depth=0, max_nodes=1000)
    roots = b.select(_window_with_buttons(3))
    # 根节点本身在 depth=0 上放行，子节点在 depth=1 被砍
    assert len(roots) == 1
    assert roots[0].children == []
    assert b.truncated is True
    assert b.truncate_reason == "max_depth=0 已满"


def test_truncate_reason_keeps_first_cause():
    """两个预算同时触顶时，先到的那条才是调用方该看的那条。"""
    b = _Builder(max_depth=0, max_nodes=1)
    b.select(_window_with_buttons(3))
    assert b.truncate_reason.startswith("max_depth=")


# ---------------------------------------------------------------------------
# text_limit
# ---------------------------------------------------------------------------


def test_text_limit_clips_with_explicit_marker():
    long_text = "x" * 50
    b = _Builder(text_limit=10)
    roots = b.select(_full(Role.TEXT, "AXStaticText", label="t", value=long_text))
    value = roots[0].value
    assert value.startswith("x" * 10)
    # 静默切一半会让模型以为值就这么长，标记必须在
    assert value.endswith("……(truncated, 50 chars)")
    assert len(value) < len(long_text) + 30


def test_text_limit_leaves_short_value_untouched():
    b = _Builder(text_limit=100)
    roots = b.select(_full(Role.TEXT, "AXStaticText", label="t", value="short"))
    assert roots[0].value == "short"


def test_no_text_limit_is_passthrough():
    long_text = "y" * 5000
    b = _Builder()
    roots = b.select(_full(Role.TEXT, "AXStaticText", label="t", value=long_text))
    assert roots[0].value == long_text


# ---------------------------------------------------------------------------
# TreeSnapshot 输出
# ---------------------------------------------------------------------------


def test_snapshot_reports_reason_only_when_truncated():
    node = TreeNode(element_id="e0", role=Role.WINDOW, label="W")
    cut = TreeSnapshot(
        channel="ax", roots=[node], truncated=True, truncated_reason="max_nodes=1 已满"
    )
    assert cut.to_dict()["truncated_reason"] == "max_nodes=1 已满"

    whole = TreeSnapshot(channel="ax", roots=[node], truncated=False)
    assert "truncated_reason" not in whole.to_dict()


def test_snapshot_omits_reason_when_flag_set_but_reason_missing():
    """没有原因就不输出字段：`truncated_reason: null` 只会让模型去解析空值。"""
    node = TreeNode(element_id="e0", role=Role.WINDOW, label="W")
    snap = TreeSnapshot(channel="uia", roots=[node], truncated=True)
    assert "truncated_reason" not in snap.to_dict()


# ---------------------------------------------------------------------------
# 透传链：resolver → provider / uia
# ---------------------------------------------------------------------------


def test_refresh_ax_passes_budget_through(monkeypatch):
    seen = {}

    def fake_snapshot(pid, window_id=None, adopt_window=False, **kw):
        seen.update(kw)
        return TreeSnapshot(channel="ax", roots=[]), []

    monkeypatch.setattr(provider, "snapshot", fake_snapshot)
    refresh_ax(Resolver(), 1, 2, max_depth=5, max_nodes=7, text_limit=9)
    assert seen == {"max_depth": 5, "max_nodes": 7, "text_limit": 9}


def test_refresh_ax_omits_none_budget_so_defaults_apply(monkeypatch):
    seen = {}

    def fake_snapshot(pid, window_id=None, adopt_window=False, **kw):
        seen.update(kw)
        return TreeSnapshot(channel="ax", roots=[]), []

    monkeypatch.setattr(provider, "snapshot", fake_snapshot)
    refresh_ax(Resolver(), 1, 2)
    # 不传 None 下去：否则 provider 侧拿到 None 会把上限当成「0 个节点」
    assert seen == {}


def test_uia_snapshot_passes_budget_by_env(monkeypatch):
    seen = {}

    def fake_run(action, window_id, target=None, value=None, timeout=0, extra_env=None):
        seen["extra"] = extra_env or {}
        return {"ok": True, "elements": [], "truncated": True,
                "truncated_reason": "max_nodes=3 已满"}

    monkeypatch.setattr(uia_win, "_run", fake_run)
    elements, truncated, reason = uia_win.snapshot(1, max_nodes=3, text_limit=20)
    assert seen["extra"] == {"CU_UIA_MAX_NODES": "3", "CU_UIA_TEXT_LIMIT": "20"}
    assert elements == [] and truncated is True
    assert reason == "max_nodes=3 已满"


def test_uia_snapshot_without_budget_sends_no_env(monkeypatch):
    seen = {}

    def fake_run(action, window_id, target=None, value=None, timeout=0, extra_env=None):
        seen["extra"] = extra_env
        return {"ok": True, "elements": []}

    monkeypatch.setattr(uia_win, "_run", fake_run)
    _, truncated, reason = uia_win.snapshot(1)
    assert seen["extra"] is None
    assert truncated is False and reason is None
