"""TIFF 像素定位的回归测试。

这一组测试保护的是一条真机踩出来的坑：旧实现「取文件尾部 size*size*4 字节」
以为是像素，实际取到了 sips 附在文件末尾的 3.3KB ICC profile。两份 ICC 完全相同，
于是**任何两张截图都被判定为没变化**——静帧、打字、翻页全是 ratio=0.0。

这类 bug 最危险的地方是它不报错：它只是安静地让「变化校验」永远说「没变」。
所以这里不去 mock 采样，而是构造带 ICC 尾部数据的真实 TIFF 字节流。
"""

from __future__ import annotations

import struct

import pytest

from computer_use.types import ComputerUseError, ErrorCode
from computer_use.vision import diff


def _tiff(
    rows: list[list[tuple[int, int, int]]],
    spp: int = 3,
    icc_tail: bytes = b"",
) -> bytes:
    """拼一个单 strip、未压缩、大端（MM）或小端（II）的 TIFF。

    刻意把像素条放在**头部附近**、把 ICC 数据塞在**文件末尾**，
    完全复刻 sips 的布局（实测 StripOffsets=38，ICC 标签在尾部）。
    """
    h = len(rows)
    w = len(rows[0])
    body = b""
    for row in rows:
        for px in row:
            body += bytes(px[:spp])
            if spp == 4:
                body += b"\xff"

    # 布局：头(8) | 像素 | ICC 数据 | IFD
    strip_off = 8
    icc_off = strip_off + len(body)
    ifd_off = icc_off + len(icc_tail)

    entries = [
        (256, 3, 1, w),  # ImageWidth (SHORT)
        (257, 3, 1, h),  # ImageLength
        (277, 3, 1, spp),  # SamplesPerPixel
        (273, 4, 1, strip_off),  # StripOffsets (LONG)
        (279, 4, 1, len(body)),  # StripByteCounts
    ]
    ifd = struct.pack(">H", len(entries))
    for tag, typ, cnt, val in entries:
        if typ == 3:
            slot = struct.pack(">H", val) + b"\x00\x00"  # SHORT 只占前两字节
        else:
            slot = struct.pack(">I", val)
        ifd += struct.pack(">HHI", tag, typ, cnt) + slot
    ifd += struct.pack(">I", 0)

    return b"MM\x00*" + struct.pack(">I", ifd_off) + body + icc_tail + ifd


def _gray(rows: int, cols: int, value: int, spp: int = 3) -> list[list[tuple[int, int, int]]]:
    return [[(value, value, value)] * cols for _ in range(rows)]


def test_pixels_are_read_from_strip_not_file_tail():
    """ICC 尾部存在时仍要读到真正的像素。这是旧实现的致命失败点。"""
    icc = bytes(range(256)) * 13  # 3328 字节，形状接近真实 ICC profile
    raw = _tiff(_gray(4, 4, 200), icc_tail=icc)
    luma = diff._tiff_luma(raw, 16)
    assert len(luma) == 16
    assert set(luma) == {200}


def test_different_content_with_identical_tail_is_detected():
    """两张图只有像素不同、ICC 完全相同：必须判为「变了」。"""
    icc = binary_icc = b"\x00\x11\x22\x33" * 800
    a = _tiff(_gray(4, 4, 10), icc_tail=icc)
    b = _tiff(_gray(4, 4, 250), icc_tail=icc)
    la = diff._tiff_luma(a, 16)
    lb = diff._tiff_luma(b, 16)
    assert diff.compare_samples(la, lb)[0] == 1.0


def test_icc_tail_bytes_do_not_leak_into_samples():
    icc = bytes([i % 256 for i in range(1024)])
    raw = _tiff(_gray(4, 4, 77), icc_tail=icc)
    assert set(diff._tiff_luma(raw, 16)) == {77}


def test_rgba_spp_is_handled():
    rows = [[(1, 2, 3)] * 4 for _ in range(4)]
    raw = _tiff(rows, spp=4)  # _tiff 会自动补 alpha 字节
    assert diff._tiff_luma(raw, 16) == [2] * 16


def test_sampling_more_pixels_than_available_decimates():
    """sips 若不按请求降采样，抽稀后长度必须仍是 max_pixels。"""
    raw = _tiff(_gray(8, 8, 100))
    assert len(diff._tiff_luma(raw, 16)) == 16


def test_missing_strip_tag_raises_instead_of_returning_empty():
    """解析失败绝不能返回空列表——空列表会被比较逻辑当成「没变化」。"""
    raw = b"MM\x00*" + struct.pack(">I", 8) + struct.pack(">H", 0) + struct.pack(">I", 0)
    with pytest.raises(ComputerUseError) as ei:
        diff._tiff_luma(raw, 16)
    assert ei.value.code == ErrorCode.INTERNAL


def test_truncated_strip_raises():
    raw = _tiff(_gray(8, 8, 5))
    with pytest.raises(ComputerUseError) as ei:
        diff._tiff_luma(raw[: len(raw) // 2], 64)
    assert ei.value.code == ErrorCode.INTERNAL


def test_garbage_input_raises():
    with pytest.raises(ComputerUseError):
        diff._tiff_luma(b"xx", 4)
