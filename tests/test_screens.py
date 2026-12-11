"""多屏混合 DPI 的坐标换算单测。

环境只有一块屏，所以真机只能验证「单屏自动退化为正确」；
副屏放在左侧（负 x）/ 上方、Retina + 非 Retina 混用这些情形，靠构造的
假显示器列表在离线状态下覆盖——这些正是换算最容易写错的地方。
"""

from __future__ import annotations

import pytest

from computer_use.types import ComputerUseError, ErrorCode
from computer_use import screens
from computer_use.screens import Display


def _retina_main() -> Display:
    return Display(
        display_id=1,
        bounds=screens.Rect(x=0, y=0, width=1680, height=1050),
        pixel_width=3360,
        pixel_height=2100,
        scale=2.0,
        is_main=True,
    )


def _external_left() -> Display:
    """外接屏挂在主屏左侧，origin.x 为负，scale=1（普通 1080p）。"""
    return Display(
        display_id=2,
        bounds=screens.Rect(x=-1920, y=120, width=1920, height=1080),
        pixel_width=1920,
        pixel_height=1080,
        scale=1.0,
    )


def _external_above_retina() -> Display:
    """副屏挂在主屏上方，负 y，2x Retina。"""
    return Display(
        display_id=3,
        bounds=screens.Rect(x=0, y=-1117, width=1920, height=1117),
        pixel_width=3840,
        pixel_height=2234,
        scale=2.0,
    )


# --------------------------------------------------------------------------
# 显示器归属
# --------------------------------------------------------------------------


def test_display_at_picks_owning_screen():
    ds = [_retina_main(), _external_left()]
    assert screens.display_at(screens.Point(100, 100), ds).display_id == 1
    assert screens.display_at(screens.Point(-500, 300), ds).display_id == 2


def test_display_at_reports_gap_between_screens():
    """副屏 y 偏移 120 时，主屏左侧上方 0~120 是空隙，点进去必须报错。"""
    ds = [_retina_main(), _external_left()]
    with pytest.raises(ComputerUseError) as ei:
        screens.display_at(screens.Point(-500, 50), ds)
    assert ei.value.code == ErrorCode.OUT_OF_BOUNDS
    # 提示里要给出布局，否则调用方无从判断
    assert "-1920" in (ei.value.hint or "")


def test_scale_is_per_display_not_global():
    ds = [_retina_main(), _external_left(), _external_above_retina()]
    assert screens.scale_at(screens.Point(10, 10), ds) == 2.0
    assert screens.scale_at(screens.Point(-10, 300), ds) == 1.0
    assert screens.scale_at(screens.Point(10, -200), ds) == 2.0


# --------------------------------------------------------------------------
# 换算
# --------------------------------------------------------------------------


def test_display_pixel_roundtrip_on_retina():
    d = _retina_main()
    p = screens.Point(420, 260)
    px = screens.to_display_pixel(d, p)
    assert px == screens.Point(840, 520)
    assert screens.from_display_pixel(d, px.x, px.y) == p


def test_display_pixel_roundtrip_on_negative_origin():
    """负 origin 的屏：屏内像素必须是 0 起步的正数，不能带着负号。"""
    d = _external_left()
    p = screens.Point(-1820, 220)  # 距该屏左上 100pt / 100pt
    px = screens.to_display_pixel(d, p)
    assert (px.x, px.y) == (100, 100)
    back = screens.from_display_pixel(d, px.x, px.y)
    assert (back.x, back.y) == (p.x, p.y)


def test_to_global_pixel_uses_owning_display():
    ds = [_retina_main(), _external_left()]
    # 主屏 100pt → 200px
    assert screens.to_global_pixel(screens.Point(100, 100), ds).x == 200
    # 副屏 100pt → 100px（不是 200，这正是"用主屏 scale 换算"会错两倍的地方）
    assert screens.to_global_pixel(screens.Point(-1820, 220), ds).x == 100


def test_from_display_pixel_rejects_zero_scale():
    bad = Display(
        display_id=9, bounds=screens.Rect(0, 0, 100, 100),
        pixel_width=100, pixel_height=100, scale=0.0,
    )
    with pytest.raises(ComputerUseError) as ei:
        screens.from_display_pixel(bad, 10, 10)
    assert ei.value.code == ErrorCode.INTERNAL


# --------------------------------------------------------------------------
# describe：给模型看的坐标语境
# --------------------------------------------------------------------------


def test_describe_includes_layout_and_scale():
    ds = [_retina_main(), _external_left()]
    info = screens.describe(screens.Point(-1820, 220), ds)
    assert info["display_id"] == 2
    assert info["scale"] == 1.0
    assert len(info["displays"]) == 2
    assert "全局逻辑坐标" in info["coordinate_system"]


def test_describe_outside_all_screens_still_returns_layout():
    ds = [_retina_main(), _external_left()]
    info = screens.describe(screens.Point(-500, 50), ds)
    assert info["error"] == str(ErrorCode.OUT_OF_BOUNDS)
    assert len(info["displays"]) == 2


# --------------------------------------------------------------------------
# 窗口跨屏：归属与混合 DPI 警告
# --------------------------------------------------------------------------


def test_displays_for_rect_sorted_by_overlap():
    """窗口大部分在主屏、只溢出一点到左侧副屏时，主屏必须排第一。"""
    ds = [_retina_main(), _external_left()]
    hits = screens.displays_for_rect(screens.Rect(-100, 300, 400, 300), ds)
    assert [d.display_id for d in hits] == [1, 2]


def test_displays_for_rect_ignores_untouched_screens():
    ds = [_retina_main(), _external_left(), _external_above_retina()]
    hits = screens.displays_for_rect(screens.Rect(100, 100, 200, 200), ds)
    assert [d.display_id for d in hits] == [1]


def test_displays_for_rect_empty_when_offscreen():
    """窗口被拖到所有屏幕之外：不能报错，返回空列表让调用方自己决定。"""
    ds = [_retina_main(), _external_left()]
    assert screens.displays_for_rect(screens.Rect(-5000, 5000, 100, 100), ds) == []


def test_describe_rect_reports_primary_and_scale():
    ds = [_retina_main(), _external_left()]
    info = screens.describe_rect(screens.Rect(100, 100, 400, 300), ds)
    assert info["primary_display"] == 1
    assert info["scale"] == 2.0
    assert "warning" not in info


def test_describe_rect_warns_on_mixed_dpi_crossing():
    """2x 主屏 + 1x 副屏，单一 scale 永远错一半，必须显式警告。"""
    ds = [_retina_main(), _external_left()]
    info = screens.describe_rect(screens.Rect(-200, 300, 600, 400), ds)
    assert info["primary_display"] == 1
    assert "warning" in info and "scale" in info["warning"]


def test_describe_rect_no_warning_when_scales_match():
    ds = [_retina_main(), _external_above_retina()]
    info = screens.describe_rect(screens.Rect(-200, -300, 600, 400), ds)
    assert "warning" not in info


def test_describe_rect_warns_when_offscreen():
    ds = [_retina_main(), _external_left()]
    info = screens.describe_rect(screens.Rect(9000, 9000, 100, 100), ds)
    assert "warning" in info and "primary_display" not in info


# --------------------------------------------------------------------------
# 真机：本机只有一块屏，至少要保证枚举结果自洽
# --------------------------------------------------------------------------


def test_list_displays_local_environment_is_consistent():
    ds = screens.list_displays()
    assert ds, "至少应当有一块显示器"
    main = ds[0]
    assert main.is_main
    # scale 必须等于 像素宽 / 逻辑宽，且与像素高 / 逻辑高一致
    assert abs(main.scale - main.pixel_width / main.bounds.width) < 1e-6
    assert abs(main.scale - main.pixel_height / main.bounds.height) < 0.02
    # 主屏左上角通常就是全局原点
    assert (main.bounds.x, main.bounds.y) == (0.0, 0.0)
    # 点进主屏中心必须能归属
    assert screens.display_at(main.bounds.center, ds).display_id == main.display_id
    # 窗口描述在这台机器上必须能正常算出 scale
    info = screens.describe_rect(main.bounds, ds)
    assert info["primary_display"] == main.display_id
