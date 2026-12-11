"""纯逻辑单测：不依赖 pyobjc，可离线运行。

覆盖坐标换算、边界校验、危险动作判定、ID 解析的失效行为。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use.dispatcher import is_risky  # noqa: E402
from computer_use.resolver import Resolver  # noqa: E402
from computer_use.types import (  # noqa: E402
    ComputerUseError,
    ErrorCode,
    Point,
    Rect,
    Role,
    Target,
    TreeSnapshot,
    TreeNode,
    WindowInfo,
)
from computer_use.vision.capture import Capture  # noqa: E402


# ---------------------------------------------------------------------------
# 几何
# ---------------------------------------------------------------------------


def test_rect_center():
    r = Rect(x=100, y=200, width=50, height=20)
    assert r.center == Point(125, 210)


def test_rect_contains_with_margin():
    r = Rect(x=0, y=0, width=100, height=100)
    assert r.contains(Point(50, 50))
    assert not r.contains(Point(-5, 50))
    assert r.contains(Point(-1, 50), margin=2.0)


def test_rect_supports_negative_origin():
    """副屏原点可能为负，contains 必须正确。"""
    r = Rect(x=-1512, y=-300, width=1512, height=982)
    assert r.contains(Point(-1000, 0))
    assert not r.contains(Point(10, 0))


# ---------------------------------------------------------------------------
# 坐标换算
# ---------------------------------------------------------------------------


def _capture(scale: float = 2.0, bounds: Rect | None = None) -> Capture:
    b = bounds or Rect(x=100, y=50, width=800, height=600)
    return Capture(
        path=Path("/tmp/fake.png"),
        window=WindowInfo(window_id=1, pid=1, app="Test", title="t", bounds=b),
        pixel_width=int(b.width * scale),
        pixel_height=int(b.height * scale),
        scale=scale,
    )


def test_pixel_to_logical_retina():
    cap = _capture()
    p = cap.pixel_to_logical(200, 100)
    assert p.x == pytest.approx(200)
    assert p.y == pytest.approx(100)


def test_pixel_to_logical_retina_offset():
    """窗口不在原点时，必须叠加窗口 origin。"""
    cap = _capture(bounds=Rect(x=300, y=200, width=400, height=300))
    p = cap.pixel_to_logical(100, 60)
    assert p.x == pytest.approx(350)
    assert p.y == pytest.approx(230)


def test_pixel_to_logical_non_integer_scale():
    cap = _capture(scale=1.5, bounds=Rect(x=0, y=0, width=100, height=100))
    p = cap.pixel_to_logical(150, 75)
    assert p.x == pytest.approx(100)
    assert p.y == pytest.approx(50)


def test_logical_to_pixel_roundtrip():
    cap = _capture(bounds=Rect(x=-200, y=20, width=640, height=480))
    orig = Point(40, 200)
    px = cap.logical_to_pixel(orig.x, orig.y)
    back = cap.pixel_to_logical(px.x, px.y)
    assert back.x == pytest.approx(orig.x)
    assert back.y == pytest.approx(orig.y)


# ---------------------------------------------------------------------------
# 危险动作判定
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    ["Delete", "删除全部", "Submit", "确认支付", "Trash", "Send message"],
)
def test_risky_labels_detected(label: str):
    t = Target(kind="coord", element_id="e1", role=Role.BUTTON, label=label)
    assert is_risky(t)


@pytest.mark.parametrize("label", ["Save", "Open", "Search", "取消", "查看"])
def test_safe_labels_pass(label: str):
    t = Target(kind="coord", element_id="e1", role=Role.BUTTON, label=label)
    assert not is_risky(t)


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------


def _snap() -> tuple[TreeSnapshot, list]:
    root = TreeNode(
        element_id="e0",
        role=Role.WINDOW,
        label="主窗口",
        bounds=Rect(0, 0, 800, 600),
        children=[
            TreeNode(element_id="e1", role=Role.BUTTON, label="保存",
                     bounds=Rect(10, 10, 80, 30)),
            TreeNode(element_id="e2", role=Role.TEXT_FIELD, label="搜索"),
        ],
    )
    return TreeSnapshot(channel="ax", roots=[root], node_count=3), [object(), object(), object()]


def test_resolver_resolves_loaded_ids():
    r = Resolver()
    snap, els = _snap()
    r.load_ax(pid=99, window_id=1, snap=snap, elements=els)
    t = r.resolve(99, 1, "e1")
    assert t.kind == "ax"
    assert t.label == "保存"
    assert t.native is not None


def test_resolver_unknown_scope_raises_stale():
    r = Resolver()
    with pytest.raises(ComputerUseError) as ei:
        r.resolve(1, 2, "e1")
    assert ei.value.code == ErrorCode.STALE_ELEMENT


def test_resolver_unknown_id_raises_stale():
    r = Resolver()
    snap, els = _snap()
    r.load_ax(pid=99, window_id=1, snap=snap, elements=els)
    with pytest.raises(ComputerUseError) as ei:
        r.resolve(99, 1, "e999")
    assert ei.value.code == ErrorCode.STALE_ELEMENT
    assert ei.value.hint


def test_resolver_scope_isolation():
    """多窗口同应用必须隔离命名空间。"""
    r = Resolver()
    snap, els = _snap()
    r.load_ax(pid=99, window_id=1, snap=snap, elements=els)
    with pytest.raises(ComputerUseError):
        r.resolve(99, 2, "e1")


def test_resolver_coord_registration():
    r = Resolver()
    r.load_ax(pid=99, window_id=1, snap=TreeSnapshot(channel="ax", roots=[]), elements=[])
    r.register_coord(
        99, 1,
        [("v1", Role.ICON, "齿轮", Rect(700, 20, 24, 24), 0.9)],
    )
    t = r.resolve(99, 1, "v1")
    assert t.kind == "coord"
    assert t.channel == "vision"
    assert t.confidence == pytest.approx(0.9)


def test_resolver_ttl_expiry():
    r = Resolver(ttl_sec=0.0)
    snap, els = _snap()
    r.load_ax(pid=99, window_id=1, snap=snap, elements=els)
    import time

    time.sleep(0.01)
    with pytest.raises(ComputerUseError) as ei:
        r.resolve(99, 1, "e1")
    assert ei.value.code == ErrorCode.STALE_ELEMENT