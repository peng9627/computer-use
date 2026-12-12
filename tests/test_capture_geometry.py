"""截图几何 fail-closed：比例失真的图不能交出、也绝不能用来换算坐标。

为什么这条必须钉住：``scale = 输出图宽 / 窗口逻辑宽`` 是唯一换算源，而窗口越出
屏幕时（拖到屏幕边缘外、跨屏、最小化）``screencapture -l`` 只交出**屏内那部分**，
像素宽因此变小，scale 随之被算错。图看起来完全正常，模型照着给坐标，偏差随离屏
距离线性增长。旧实现只把 ``scale_check.ok=false`` 附在返回值里——模型不会读它，
读完也不改变它给出的坐标。

所以分三层守：

1. ``screens.fit_rect`` —— 窗口是否**完整**落在一块屏内（相交不算）；
2. ``capture.coordinate_problem`` —— 几何 + 比例自洽两条合一，返回可读原因；
3. 服务层（``_vision_tree`` / ``screenshot`` / ``register_points(pixel=True)``）
   —— 拿不到可信比例就不交图、不换算。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from computer_use import screens
from computer_use.types import ComputerUseError, ErrorCode, Rect, WindowInfo
from computer_use.vision import capture


def _png(width: int = 32, height: int = 32) -> bytes:
    """最小合法 PNG（要比 100 字节大，否则会被当成「输出为空」）。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(
        b"\x00" + bytes((i * 7 + 13) % 251 for i in range(width * 3)) for _ in range(height)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _display(x: float, y: float, w: float, h: float, scale: float = 2.0, did: int = 1):
    return screens.Display(
        display_id=did, bounds=Rect(x, y, w, h),
        pixel_width=int(w * scale), pixel_height=int(h * scale), scale=scale,
    )


# ---------------------------------------------------------------------------
# fit_rect：完整落屏才算
# ---------------------------------------------------------------------------


def test_fit_rect_accepts_window_fully_inside():
    ok, note, d = screens.fit_rect(Rect(100, 100, 800, 600), displays=[_display(0, 0, 1680, 1050)])
    assert ok is True
    assert d is not None and d.display_id == 1
    assert "完整" in note


def test_fit_rect_rejects_window_half_off_screen():
    """相交不等于安全：露出屏幕的那一半被丢弃，scale 会错一倍。"""
    ok, note, _ = screens.fit_rect(Rect(1200, 100, 800, 600), displays=[_display(0, 0, 1680, 1050)])
    assert ok is False
    assert "一部分" in note


def test_fit_rect_rejects_window_entirely_off_screen():
    ok, note, _ = screens.fit_rect(Rect(9000, 9000, 400, 300), displays=[_display(0, 0, 1680, 1050)])
    assert ok is False
    assert "不相交" in note


def test_fit_rect_tolerates_shadow_pixels():
    """窗口阴影/圆角会越界 1~2pt，那是常态，不能判成异常。"""
    ok, _note, _ = screens.fit_rect(Rect(-1, -1, 1682, 1052), displays=[_display(0, 0, 1680, 1050)])
    assert ok is True


def test_fit_rect_accepts_secondary_display_with_negative_origin():
    """副屏 origin 可能为负：判定必须用各屏自己的 bounds，而不是假设 (0,0)。"""
    ds = [_display(0, 0, 1680, 1050, did=1), _display(-1512, -300, 1512, 982, did=2)]
    ok, note, d = screens.fit_rect(Rect(-1400, -200, 800, 600), displays=ds)
    assert ok is True
    assert d is not None and d.display_id == 2
    assert "-1512" not in note


def test_fit_rect_skips_check_when_display_enumeration_fails(monkeypatch):
    """枚举失败是「本机缺能力」，不是「几何异常」：不能因此把截图路径整条堵死。"""

    def boom():
        raise ComputerUseError(ErrorCode.INTERNAL, "no quartz")

    monkeypatch.setattr(screens, "list_displays", boom)
    ok, note, d = screens.fit_rect(Rect(0, 0, 100, 100))
    assert ok is True and d is None
    assert "跳过几何校验" in note


# ---------------------------------------------------------------------------
# coordinate_problem：几何与比例合一
# ---------------------------------------------------------------------------


def _cap(geometry_ok: bool = True, scale: float = 2.0, note: str = "窗口只有一部分在屏内") -> capture.Capture:
    win = WindowInfo(1, 2, "App", "t", Rect(0, 0, 400, 300))
    return capture.Capture(
        path=Path("/dev/null"), window=win,
        pixel_width=int(400 * scale), pixel_height=int(300 * scale), scale=scale,
        geometry_ok=geometry_ok, geometry_note="" if geometry_ok else note,
    )


def test_coordinate_problem_none_when_geometry_and_scale_agree():
    assert capture.coordinate_problem(_cap()) is None


def test_coordinate_problem_reports_geometry_note():
    note = capture.coordinate_problem(_cap(geometry_ok=False))
    assert note == "窗口只有一部分在屏内"


def test_coordinate_problem_reports_aspect_mismatch():
    """高向比例与宽向不一致 = 截图期间窗口尺寸变了，同样不能换算。"""
    win = WindowInfo(1, 2, "App", "t", Rect(0, 0, 400, 300))
    bad = capture.Capture(Path("/dev/null"), win, 800, 900, 2.0)
    note = capture.coordinate_problem(bad)
    assert note is not None and "不一致" in note


def test_coordinate_problem_rejects_additive_width_padding():
    """宽向多出一截像素（阴影/边缘被拍进来）必须拦，哪怕比例差没超 5%。

    真机现象（文本编辑窗口）：523pt 宽，CG 直取 1046px，``screencapture -l``
    交 1106px 且左侧含非透明边缘像素。60/523 = 5.4%，相对阈值能拦；
    但同一个 60px 落到 1680pt 宽的窗口上只有 1.8%，纯相对阈值就放行了，
    而它同样让每个像素对应的逻辑距离缩水 1.8%——模型按图给 800px 会偏差 14pt。
    """
    for width in (523, 1680):
        win = WindowInfo(1, 2, "App", "t", Rect(0, 0, width, 1025))
        cap = capture.Capture(
            Path("/dev/null"), win,
            pixel_width=int(width * 2) + 60, pixel_height=2050, scale=(width * 2 + 60) / width,
        )
        note = capture.coordinate_problem(cap)
        assert note is not None and "相差" in note, f"{width}pt 窗口的 60px 补边未被拦下：{note}"


def test_coordinate_problem_accepts_rounding_slack():
    """非整数缩放档位下的舍入误差不能误伤：3360px 宽允许 ~1.7px。"""
    win = WindowInfo(1, 2, "App", "t", Rect(0, 0, 1600, 1000))
    cap = capture.Capture(
        Path("/dev/null"), win, 3360 + 1, 2100, (3360 + 1) / 1600,
    )
    assert capture.coordinate_problem(cap) is None


def test_verify_scale_large_window_needs_pixel_level_check():
    """与上一条互补：只靠 5% 相对阈值时这里会被误判为「只是非整数缩放」。"""
    win = WindowInfo(1, 2, "App", "t", Rect(0, 0, 1680, 1025))
    cap = capture.Capture(Path("/dev/null"), win, 3360 + 60, 2050, 3420 / 1680)
    ok, note = capture.verify_scale(cap)
    assert not ok and "相差" in note


# ---------------------------------------------------------------------------
# capture_window 把判定带进结果对象
# ---------------------------------------------------------------------------


@pytest.fixture()
def patched(monkeypatch, tmp_path):
    import computer_use.permissions as perm_mod

    monkeypatch.setattr(perm_mod, "require_screen_recording", lambda: None)
    monkeypatch.setattr(capture, "prune_shots", lambda *a, **k: 0)

    def run(cmd, **kw):
        Path(cmd[-1]).write_bytes(_png(64, 48))
        return None

    monkeypatch.setattr(capture.subprocess, "run", run)
    return monkeypatch


def test_capture_window_marks_partial_window_geometry(patched):
    """窗口半出屏时仍然出图（读文字有用），但必须带上几何标记。"""
    patched.setattr(
        capture, "get_window",
        lambda wid: WindowInfo(wid, 9, "App", "t", Rect(1200, 100, 800, 600)),
    )
    patched.setattr(screens, "list_displays", lambda: [_display(0, 0, 1680, 1050)])
    cap = capture.capture_window(1)
    assert cap.geometry_ok is False
    assert "一部分" in cap.geometry_note
    assert cap.to_dict()["geometry"]["ok"] is False


def test_capture_window_default_shape_stays_clean(patched):
    """正常窗口不许在输出里多出 geometry 字段：老调用方的形状断言不能变。"""
    patched.setattr(
        capture, "get_window",
        lambda wid: WindowInfo(wid, 9, "App", "t", Rect(100, 100, 400, 300)),
    )
    patched.setattr(screens, "list_displays", lambda: [_display(0, 0, 1680, 1050)])
    cap = capture.capture_window(1)
    assert cap.geometry_ok is True
    assert "geometry" not in cap.to_dict()
