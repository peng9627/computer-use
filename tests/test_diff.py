"""界面变化校验（vision.diff）单测。

不依赖真实截图：采样后端的 sips 调用被替换成「直接读源文件」的假实现，
所有 PNG 都是现场用最小合法 PNG 拼出来的。真机验收在磁盘之外做。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from computer_use.types import ComputerUseError, ErrorCode
from computer_use.vision import diff


# --------------------------------------------------------------------------
# 工具：生成最小合法 PNG（纯色）
# --------------------------------------------------------------------------


def _png_bytes(rgb: tuple[int, int, int], w: int = 4, h: int = 4) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack("!I", len(data)) + tag + data
            + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack("!IIBBBBB", w, h, 8, 2, 0, 0, 0)  # 8bit RGB
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _write_png(path: Path, rgb, w=4, h=4) -> Path:
    path.write_bytes(_png_bytes(rgb, w, h))
    return path


# --------------------------------------------------------------------------
# compare_samples：纯函数，判定逻辑的核心
# --------------------------------------------------------------------------


def test_identical_samples_are_unchanged():
    a = [10, 20, 30] * 100
    ratio, total = diff.compare_samples(a, list(a))
    assert ratio == 0.0
    assert total == 300


def test_small_noise_below_pixel_delta_is_ignored():
    """光标闪烁 / 抗锯齿抖动：单通道差 <= PIXEL_DELTA 不算变化。"""
    a = [100] * 100
    b = [100 + diff.PIXEL_DELTA] * 100
    ratio, _ = diff.compare_samples(a, b)
    assert ratio == 0.0


def test_noise_just_above_delta_counts():
    a = [100] * 100
    b = [100 + diff.PIXEL_DELTA + 1] * 100
    ratio, _ = diff.compare_samples(a, b)
    assert ratio == 1.0


def test_partial_change_ratio_is_proportional():
    a = [0] * 1000
    b = list(a)
    for i in range(0, 1000, 10):  # 10% 的像素变了
        b[i] = 255
    ratio, _ = diff.compare_samples(a, b)
    assert ratio == pytest.approx(0.1)


def test_length_mismatch_raises():
    """两次截图尺寸不同说明窗口在动作期间变了，必须报错而不是给出假结论。"""
    with pytest.raises(ComputerUseError) as ei:
        diff.compare_samples([1, 2, 3], [1, 2])
    assert ei.value.code == ErrorCode.INTERNAL


def test_empty_samples_raise():
    with pytest.raises(ComputerUseError):
        diff.compare_samples([], [])


# --------------------------------------------------------------------------
# 采样：sips 被替换成「读原文件尾部」
# --------------------------------------------------------------------------


@pytest.fixture
def fake_sampler(monkeypatch, tmp_path):
    """把 _sample_pixels 换成「按图片字节首字节决定颜色」的确定性替身。"""
    calls: list[tuple[Path, int]] = []

    def fake(path: Path, size: int) -> list[int]:
        calls.append((path, size))
        seed = path.read_bytes()[0]
        return [seed] * (size * size)

    monkeypatch.setattr(diff, "_sample_pixels", fake)
    return calls


def test_snapshot_returns_path_and_samples(fake_sampler, monkeypatch, tmp_path):
    monkeypatch.setattr(
        "computer_use.vision.capture.capture_window",
        lambda wid, out_dir=None: type("C", (), {"path": _write_png(tmp_path / "a.png", (9, 9, 9))})(),
    )
    path, px = diff.snapshot(7, size=4)
    assert isinstance(path, Path)
    assert len(px) == 16
    assert fake_sampler and fake_sampler[0][1] == 4


def test_take_before_returns_none_when_capture_fails(monkeypatch):
    """截图失败不能让动作失败：校验只是附加信息。"""
    def boom(*a, **kw):
        raise ComputerUseError(ErrorCode.PERMISSION_DENIED, "no permission")

    monkeypatch.setattr("computer_use.vision.capture.capture_window", boom)
    assert diff.take_before(7) is None


# --------------------------------------------------------------------------
# diff_window：端到端（含失败降级）
# --------------------------------------------------------------------------


def _patch_capture(monkeypatch, colors, root: Path):
    """colors 是依次返回的颜色列表，用完后重复最后一个。

    每张图都写到**不同路径**，因为采样替身靠路径区分两次截图。
    输出目录由调用方给：写死 ``/tmp`` 在 Windows 上会解析成当前盘符根目录
    下的 ``\\tmp``，那里不保证存在，测试会以 FileNotFoundError 而非断言失败告终。
    """
    seq = list(colors)
    n = 0

    def fake(wid, out_dir=None):
        nonlocal n
        c = seq.pop(0) if len(seq) > 1 else seq[0]
        p = root / f"cu-diff-{n}.png"
        n += 1
        return type("C", (), {"path": _write_png(p, c)})()

    monkeypatch.setattr("computer_use.vision.capture.capture_window", fake)


def test_diff_window_detects_change(monkeypatch, tmp_path):
    # 采样值按「读的是哪个路径」区分：同一张图稳定，不同图必不同。
    # 不能用文件字节做种子——两张 PNG 都以固定魔数开头，首字节是一样的。
    # 也不能用 path.name：同名文件会复写，必须区分**每次调用**。
    counter = iter(range(2))
    monkeypatch.setattr(
        diff, "_sample_pixels",
        lambda path, size: [next(counter) * 200] * (size * size),
    )
    _patch_capture(monkeypatch, [(1, 1, 1), (2, 2, 2)], tmp_path)
    res = diff.diff_window(7, settle_sec=0, size=4)
    assert res.unknown is False
    assert res.changed is True
    assert res.ratio == 1.0


def test_diff_window_reports_no_change(monkeypatch, tmp_path):
    monkeypatch.setattr(diff, "_sample_pixels", lambda path, size: [5] * (size * size))
    _patch_capture(monkeypatch, [(1, 1, 1)], tmp_path)
    res = diff.diff_window(7, settle_sec=0, size=4)
    assert res.changed is False
    assert res.unknown is False
    assert "suspect" not in res.to_dict()


def test_diff_window_marks_unknown_on_capture_failure(monkeypatch):
    def boom(*a, **kw):
        raise ComputerUseError(ErrorCode.TIMEOUT, "截图超时")

    monkeypatch.setattr("computer_use.vision.capture.capture_window", boom)
    res = diff.diff_window(7, settle_sec=0, size=4)
    assert res.unknown is True
    assert res.changed is False
    assert "无法判断" in res.note


def test_diff_result_dict_shape():
    r = diff.DiffResult(changed=True, ratio=0.25, sample=48, capture_ms=123.4)
    d = r.to_dict()
    assert d["changed"] is True
    assert d["change_ratio"] == 0.25
    assert "capture_ms" in d
    assert "unknown" not in d


def test_unknown_result_marks_flag_in_dict():
    r = diff.DiffResult(changed=False, ratio=0.0, sample=48, capture_ms=1.0, unknown=True, note="x")
    d = r.to_dict()
    assert d["unknown"] is True
    assert d["note"] == "x"


def test_cleanup_tolerates_none_and_missing(tmp_path):
    diff.cleanup(None)
    diff.cleanup((tmp_path / "cu-definitely-not-here.png", []))
