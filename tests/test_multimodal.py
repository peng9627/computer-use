"""视觉兜底通道的离线验证：坐标换算、角色归一、AX→视觉自动降级。

全程不截图、不产生真实输入：窗口信息与截图对象都用替身。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use import mcp_server as srv  # noqa: E402
from computer_use import vision as vision_capture  # noqa: E402
from computer_use import windows as win_mod  # noqa: E402
from computer_use.types import (  # noqa: E402
    ComputerUseError,
    ErrorCode,
    Point,
    Rect,
    Role,
    TreeSnapshot,
    WindowInfo,
)
from computer_use.vision import multimodal  # noqa: E402
from computer_use.vision import capture as cap_mod  # noqa: E402

WIN = WindowInfo(window_id=7, pid=42, app="T", title="t", bounds=Rect(100, 100, 400, 300))


# -- 坐标换算 ---------------------------------------------------------------


def test_clamp_shrinks_partially_outside_rect():
    """贴边按钮：模型给的框越界一点，应被收缩进窗口而不是被拒绝。"""
    r = multimodal.clamp_rect_to_window(Rect(450, 350, 100, 100), WIN.bounds)
    assert r.x == 450 and r.y == 350
    assert r.x + r.width == 500 and r.y + r.height == 400
    assert r.width == 50 and r.height == 50


def test_clamp_rejects_fully_outside_rect():
    with pytest.raises(ComputerUseError) as ei:
        multimodal.clamp_rect_to_window(Rect(900, 900, 20, 20), WIN.bounds)
    assert ei.value.code is ErrorCode.OUT_OF_BOUNDS


def test_clamp_replaces_degenerate_rect_with_point_box():
    """宽或高 <= 0 时按半径造框，避免零尺寸目标被 dispatcher 判越界。"""
    r = multimodal.clamp_rect_to_window(Rect(200, 200, 0, 0), WIN.bounds)
    assert r.width == multimodal.DEFAULT_POINT_RADIUS * 2
    assert r.height == multimodal.DEFAULT_POINT_RADIUS * 2


def test_point_to_rect_centers_on_point():
    r = multimodal.point_to_rect(Point(300, 250), radius=10)
    assert (r.x, r.y, r.width, r.height) == (290, 240, 20, 20)


def test_resolve_box_point_becomes_small_rect():
    r = multimodal.resolve_box(300, 250, None, None)
    assert r.center.x == 300 and r.center.y == 250


def test_resolve_box_keeps_explicit_rect():
    r = multimodal.resolve_box(120, 140, 226, 31)
    assert r == Rect(120, 140, 226, 31)


def test_resolve_box_zero_size_falls_back_to_point():
    """模型常给 width/height = 0 表示「就这个点」。"""
    r = multimodal.resolve_box(300, 250, 0, 0)
    assert r.width == multimodal.DEFAULT_POINT_RADIUS * 2


def test_resolve_box_requires_xy():
    with pytest.raises(ComputerUseError) as ei:
        multimodal.resolve_box(None, 250, 10, 10)
    assert ei.value.code is ErrorCode.UNRESOLVABLE


# -- 角色归一 ---------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expect",
    [
        ("button", Role.BUTTON),
        ("BTN", Role.BUTTON),
        ("text_field", Role.TEXT_FIELD),
        ("Text Field", Role.TEXT_FIELD),
        ("input", Role.TEXT_FIELD),
        ("menuitem", Role.MENU_ITEM),
        ("select", Role.DROP_DOWN),
        ("image", Role.ICON),
        (None, Role.UNKNOWN),
        ("", Role.UNKNOWN),
        ("nonsense", Role.UNKNOWN),
    ],
)
def test_coerce_role(raw, expect):
    assert multimodal._coerce_role(raw) is expect


def test_as_target_spec_clamps_confidence_and_drops_id():
    _, role, label, bounds, conf = multimodal.as_target_spec(
        "button", "确定", Rect(1, 2, 3, 4), 1.7
    )
    assert role is Role.BUTTON and label == "确定" and conf == 1.0
    assert bounds == Rect(1, 2, 3, 4)


def test_as_target_spec_invalid_role_degrades():
    """非法角色必须退化成 UNKNOWN，否则会污染 RISKY 判定与降级逻辑。"""
    assert multimodal.as_target_spec("hack", "", Rect(0, 0, 1, 1))[1] is Role.UNKNOWN


# -- register_points：部分拒绝不拖垮整批 -------------------------------------


class _FakeCap:
    """截图替身：只提供 register_points 需要的字段。"""

    def __init__(self, window: WindowInfo, scale: float = 2.0):
        self.window = window
        self.scale = scale
        self.pixel_width = int(window.bounds.width * scale)
        self.pixel_height = int(window.bounds.height * scale)
        #: 真实 Capture 一定有 path（视觉降级靠它把图交给 MCP Image）
        self.path = Path("placeholder.png")
        #: 几何与比例自洽：Service 层在交图前会判，替身必须仿真实/
        self.geometry_ok = True
        self.geometry_note = ""

    def pixel_to_logical(self, x: float, y: float) -> Point:
        return Point(self.window.bounds.x + x / self.scale, self.window.bounds.y + y / self.scale)

    def to_dict(self):
        return {"path": str(self.path), "scale": self.scale}


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setattr(win_mod, "get_window", lambda wid: WIN)
    # ``_pid_is_browser`` 会在进 AX 前按 pid 枚举窗口；不替换的话
    # 用例会去调真实的窗口枚举（Windows 上是 User32，属真机操作）。
    monkeypatch.setattr(win_mod, "list_windows_by_pid", lambda pid: [WIN])
    # capture_window 内部自己调 get_window 反查窗口，两个模块都要替身
    monkeypatch.setattr(cap_mod, "get_window", lambda wid: WIN)
    fake_cap = _FakeCap(WIN)
    # mcp_server 通过包属性 vision.capture 引用，因此两处都要指向替身
    # 替身要吃掉 capture_window 的全部关键字参数（fmt / max_dimension）：
    # 视觉通道会把 max_dimension 一路透传下来，签名写死就会在用例里炸。
    monkeypatch.setattr(cap_mod, "capture_window", lambda wid, d, **kw: fake_cap)
    monkeypatch.setattr(vision_capture, "capture_window", lambda wid, d, **kw: fake_cap)
    monkeypatch.setattr(cap_mod, "verify_scale", lambda cap: (True, "ok"))
    monkeypatch.setattr(vision_capture, "verify_scale", lambda cap: (True, "ok"))
    return srv.ComputerUse()


def test_register_points_keeps_good_ones_when_some_out_of_bounds(server):
    out = server.register_points(
        7,
        [
            {"x": 200, "y": 200, "role": "button", "label": "好"},
            {"x": 9999, "y": 9999, "role": "button", "label": "坏"},
            {"x": 300, "y": 300},
        ],
    )
    assert [r["label"] for r in out["registered"]] == ["好", ""]
    assert len(out["rejected"]) == 1
    assert out["rejected"][0]["error"] == str(ErrorCode.OUT_OF_BOUNDS)
    assert "被丢弃" in out["guidance"]


def test_register_points_assigns_sequential_v_ids(server):
    a = server.register_points(7, [{"x": 200, "y": 200}])
    b = server.register_points(7, [{"x": 210, "y": 210}, {"x": 220, "y": 220}])
    assert a["registered"][0]["id"] == "v0"
    assert [r["id"] for r in b["registered"]] == ["v1", "v2"]


def test_register_points_pixel_mode_converts(server):
    """pixel=True：按截图像素给，原点在窗口左上，需按 scale 换算。"""
    out = server.register_points(7, [{"x": 200, "y": 100, "pixel": True}], pixel=True)
    b = out["registered"][0]["bounds"]
    # 窗口原点 (100,100) + 像素 (200,100)/2 → 中心 (200, 150)
    assert b["x"] + b["width"] / 2 == pytest.approx(200.0)
    assert b["y"] + b["height"] / 2 == pytest.approx(150.0)


def test_register_points_empty_is_error(server):
    with pytest.raises(ComputerUseError) as ei:
        server.register_points(7, [])
    assert ei.value.code is ErrorCode.UNRESOLVABLE


def test_register_points_then_resolve(server):
    """登记的 v* 必须能被 resolver 解析，才能进入 dispatcher 的三道校验。"""
    out = server.register_points(7, [{"x": 250, "y": 220, "role": "button"}])
    eid = out["registered"][0]["id"]
    t = server.resolver.resolve(42, 7, eid)
    assert t.channel == "vision" and t.kind == "coord"


# -- get_ui_tree：AX 优先、视觉自动降级 -------------------------------------


def _patch_ax(monkeypatch, snapshot):
    """替换 refresh_ax：AX 采集的结果由用例直接给定。"""

    def fake_refresh(resolver, pid, window_id, adopt_window=False, **budget):
        return snapshot

    monkeypatch.setattr(srv, "refresh_ax", fake_refresh)


def test_get_ui_tree_force_vision_skips_ax(server, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("force_vision 不应触碰 AX")

    monkeypatch.setattr(srv, "refresh_ax", boom)
    out = server.get_ui_tree(window_id=7, force_vision=True)
    assert out["channel"] == "vision"
    assert "degraded_from" not in out


def test_get_ui_tree_degrades_when_permission_denied(server, monkeypatch):
    def deny():
        raise ComputerUseError(ErrorCode.PERMISSION_DENIED, "no ax")

    monkeypatch.setattr(srv.permissions, "require_accessibility", deny)
    out = server.get_ui_tree(window_id=7)
    assert out["channel"] == "vision"
    assert out["degraded_from"] == "ax"
    assert out["degraded_reason"] == str(ErrorCode.PERMISSION_DENIED)
    assert out["coordinate_system"]["kind"] == "global_logical"
    assert out["coordinate_system"]["scale"] == 2.0


def test_get_ui_tree_degrades_when_ax_empty(server, monkeypatch):
    monkeypatch.setattr(srv.permissions, "require_accessibility", lambda: None)
    snap = TreeSnapshot(channel="ax", roots=[], node_count=0)
    _patch_ax(monkeypatch, snapshot=snap)
    monkeypatch.setattr(
        "computer_use.ax.provider.is_empty_tree", lambda s: True
    )
    out = server.get_ui_tree(window_id=7)
    assert out["channel"] == "vision" and out["degraded_reason"] == "AX_EMPTY"


def test_get_ui_tree_degrades_too_sparse_and_keeps_ax_tree(server, monkeypatch):
    monkeypatch.setattr(srv.permissions, "require_accessibility", lambda: None)
    snap = TreeSnapshot(channel="ax", roots=[], node_count=1)
    _patch_ax(monkeypatch, snapshot=snap)
    monkeypatch.setattr("computer_use.ax.provider.is_empty_tree", lambda s: False)
    monkeypatch.setattr("computer_use.ax.provider.is_too_sparse", lambda s: True)
    out = server.get_ui_tree(window_id=7)
    assert out["channel"] == "vision" and out["degraded_reason"] == "AX_TOO_SPARSE"
    # 过瘦时把 AX 结果带回去，模型仍有窗口 bounds 可参照
    assert out["ax_fallback_tree"]["channel"] == "ax"


def test_get_ui_tree_both_channels_down_reports_both(server, monkeypatch):
    def deny():
        raise ComputerUseError(ErrorCode.PERMISSION_DENIED, "no ax")

    def no_capture(*a, **kw):
        raise ComputerUseError(ErrorCode.PERMISSION_DENIED, "no screen recording")

    monkeypatch.setattr(srv.permissions, "require_accessibility", deny)
    monkeypatch.setattr(cap_mod, "capture_window", no_capture)
    with pytest.raises(ComputerUseError) as ei:
        server.get_ui_tree(window_id=7)
    assert "AX 与视觉通道都不可用" in ei.value.message
    assert "视觉侧" in (ei.value.hint or "")


# -- 视觉结果必须真的把图带出去 ----------------------------------------------


def test_vision_tree_carries_image_path_for_transport(server):
    """视觉结果里必须携带截图路径，工具层才能把它转成 MCP Image。

    设计承诺「把截图交给多模态模型」；只给坐标不给图，模型根本无从定位。
    """
    out = server.get_ui_tree(window_id=7, force_vision=True)
    assert out["image_path"] == "placeholder.png"


def test_vision_tree_reports_screen_context(server, monkeypatch):
    """视觉通道需要告诉调用方这块窗口在哪块屏、scale 多少。"""
    import computer_use.screens as screens

    monkeypatch.setattr(screens, "list_displays", lambda: [
        screens.Display(display_id=1, bounds=Rect(0, 0, 1680, 1050),
                        pixel_width=3360, pixel_height=2100, scale=2.0, is_main=True),
    ])
    out = server.get_ui_tree(window_id=7, force_vision=True)
    screen = out["screen"]
    assert screen["primary_display"] == 1
    assert screen["scale"] == 2.0
    assert screen["window_displays"] == [1]


def test_vision_tree_survives_display_enumeration_failure(server, monkeypatch):
    import computer_use.screens as screens

    def boom(rect, ds=None):
        raise ComputerUseError(ErrorCode.INTERNAL, "no display info")

    monkeypatch.setattr(screens, "describe_rect", boom)
    out = server.get_ui_tree(window_id=7, force_vision=True)
    assert out["channel"] == "vision"
    assert out["screen"]["error"] == str(ErrorCode.INTERNAL)


# -- 几何失真时 fail-closed：不交图、不换算 -------------------------------


def _partial_cap(monkeypatch):
    """把替身换成一扇「窗口只有一半在屏内」的截图。"""
    bad = _FakeCap(WIN)
    bad.geometry_ok = False
    bad.geometry_note = "窗口只有一部分在显示器 1 内"
    monkeypatch.setattr(cap_mod, "capture_window", lambda *a, **kw: bad)
    monkeypatch.setattr(vision_capture, "capture_window", lambda *a, **kw: bad)
    dropped: list[Path] = []
    # mcp_server 里的 vision_capture 就是 capture 模块本身，drop_shot 也要在它上面替换
    monkeypatch.setattr(cap_mod, "drop_shot", lambda p: dropped.append(p))
    return bad, dropped


def test_vision_tree_refuses_to_hand_out_a_distorted_image(server, monkeypatch):
    """只把 ``ok=false`` 附在返回值里等于没报：模型不会读那个字段，它只看图。"""
    _bad, dropped = _partial_cap(monkeypatch)
    with pytest.raises(ComputerUseError) as ei:
        server.get_ui_tree(window_id=7, force_vision=True)
    assert ei.value.code is ErrorCode.OUT_OF_BOUNDS
    assert "不返回坐标图" in ei.value.message
    # 图已经截好了，不交出去就必须删掉，否则每次失败漏一张 PNG
    assert dropped == [Path("placeholder.png")]


def test_screenshot_refuses_distorted_image(server, monkeypatch):
    _bad, dropped = _partial_cap(monkeypatch)
    with pytest.raises(ComputerUseError) as ei:
        server.screenshot(7)
    assert ei.value.code is ErrorCode.OUT_OF_BOUNDS
    assert dropped == [Path("placeholder.png")]


def test_register_points_pixel_mode_refuses_distorted_scale(server, monkeypatch):
    """这是唯一会把错 scale 直接变成错点击的入口。"""
    _bad, _dropped = _partial_cap(monkeypatch)
    with pytest.raises(ComputerUseError) as ei:
        server.register_points(7, [{"x": 200, "y": 100}], pixel=True)
    assert ei.value.code is ErrorCode.OUT_OF_BOUNDS
    assert "拒绝按像素换算" in ei.value.message


def test_register_points_global_coords_still_work_when_geometry_is_bad(server, monkeypatch):
    """不传 pixel=true 就不需要 scale，没必要因为窗口半出屏就拒绝登记。"""
    _partial_cap(monkeypatch)
    out = server.register_points(7, [{"x": 250, "y": 220}])
    assert out["ok"] is True and out["registered"]
