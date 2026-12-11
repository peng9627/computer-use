"""截图层的离线单测：非 PNG 尺寸解析、缓存清理。

真机截图在 test_core.py 的换算用例和手工验证里覆盖；这里锁的是
「fmt 参数真的能用」和「缓存不会只增不减」这两条曾经出过错的地方。
"""

from __future__ import annotations

import os
import time
import zlib
import struct
from pathlib import Path

import pytest

from computer_use.vision import capture
from computer_use.types import ComputerUseError


def _has_quartz() -> bool:
    try:
        import Quartz  # noqa: F401
    except Exception:
        return False
    return True


def _write_png(path: Path, width: int, height: int) -> Path:
    """手写一个最小合法 PNG（纯色），不引入 Pillow。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    path.write_bytes(png)
    return path


def _convert(png: Path, out: Path, uti: str) -> Path:
    """用系统 ImageIO 把 PNG 转成其它格式，模拟 screencapture -t jpeg。"""
    import Quartz
    from Foundation import NSURL

    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(png)), None)
    img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    dest = Quartz.CGImageDestinationCreateWithURL(
        NSURL.fileURLWithPath_(str(out)), uti, 1, None
    )
    Quartz.CGImageDestinationAddImage(dest, img, None)
    assert Quartz.CGImageDestinationFinalize(dest)
    return out


# --------------------------------------------------------------------------
# 尺寸解析：PNG 走快路径，其它格式交给 ImageIO
# --------------------------------------------------------------------------


def test_png_size_reads_ihdr(tmp_path):
    p = _write_png(tmp_path / "a.png", 7, 5)
    assert capture._png_size(p) == (7, 5)


def test_png_size_rejects_non_png(tmp_path):
    p = tmp_path / "a.bin"
    p.write_bytes(b"not a png at all, but long enough to be 33 bytes....")
    with pytest.raises(ComputerUseError):
        capture._png_size(p)


@pytest.mark.skipif(not _has_quartz(), reason="缺少 pyobjc（离线环境）")
@pytest.mark.parametrize("uti,ext", [("public.jpeg", "jpeg"), ("public.tiff", "tiff")])
def test_image_size_falls_back_for_non_png(tmp_path, uti, ext):
    """回归：fmt=jpeg 时截图已经生成，却报「不是有效 PNG」。"""
    png = _write_png(tmp_path / "src.png", 9, 4)
    out = _convert(png, tmp_path / f"out.{ext}", uti)
    assert capture._image_size(out) == (9, 4)


def test_image_size_rejects_garbage(tmp_path):
    p = tmp_path / "broken.png"
    p.write_bytes(b"\x00" * 64)
    with pytest.raises(ComputerUseError):
        capture._image_size(p)


# --------------------------------------------------------------------------
# 缓存清理
# --------------------------------------------------------------------------


def _touch(path: Path, age_sec: float) -> Path:
    path.write_bytes(b"x" * 32)
    past = time.time() - age_sec
    os.utime(path, (past, past))
    return path


# --------------------------------------------------------------------------
# fmt 白名单
# --------------------------------------------------------------------------


def test_normalize_format_defaults_to_png():
    assert capture.normalize_format(None) == "png"
    assert capture.normalize_format("") == "png"


def test_normalize_format_accepts_supported_values():
    for v in ("png", "jpeg", "jpg", "tiff", "PNG", " JPEG "):
        assert capture.normalize_format(v) == v.strip().lower()


@pytest.mark.parametrize("bad", ["png/../../x", "gif", "webp", ".png", "p ng", ".."])
def test_normalize_format_rejects_unknown(bad):
    """fmt 会被拼进文件名。不校验就能把截图写到目标目录之外。"""
    with pytest.raises(ComputerUseError) as ei:
        capture.normalize_format(bad)
    assert "不支持的截图格式" in ei.value.message


def test_capture_window_validates_fmt_before_touching_disk(tmp_path, monkeypatch):
    """非法 fmt 必须在创建目录/调 screencapture 之前就被拦下。

    否则 screencapture 对非法 ``-t`` 只返回 exit=1 且不落盘，
    调用方会看到「截图输出为空」并被误导去查屏幕录制权限。
    """
    import computer_use.vision.capture as cap_mod

    touched = []
    monkeypatch.setattr(cap_mod, "get_window", lambda wid: touched.append("win"))

    with pytest.raises(ComputerUseError):
        capture.capture_window(1, out_dir=tmp_path, fmt="png/../../evil")
    assert touched == []
    assert list(tmp_path.iterdir()) == []


def test_prune_shots_removes_expired_and_keeps_fresh(tmp_path):
    old = _touch(tmp_path / "win141_1.png", capture.SHOT_TTL_SEC + 60)
    new = _touch(tmp_path / "win141_2.png", 5)
    assert capture.prune_shots(tmp_path) == 1
    assert not old.exists() and new.exists()


def test_prune_shots_never_touches_foreign_files(tmp_path):
    """out_dir 可能被指向公共目录，不能删别人的文件。"""
    foreign = _touch(tmp_path / "photo.jpg", capture.SHOT_TTL_SEC + 60)
    _touch(tmp_path / "win7_9.png", capture.SHOT_TTL_SEC + 60)
    assert capture.prune_shots(tmp_path) == 1
    assert foreign.exists()


def test_prune_shots_is_bounded_per_call(tmp_path):
    for i in range(capture.SHOT_PRUNE_BATCH + 10):
        _touch(tmp_path / f"win1_{i}.png", capture.SHOT_TTL_SEC + 60)
    removed = capture.prune_shots(tmp_path)
    assert removed == capture.SHOT_PRUNE_BATCH, "单次清理必须有上限，避免长时间遍历"


def test_prune_shots_missing_dir_is_noop(tmp_path):
    assert capture.prune_shots(tmp_path / "nope") == 0
    assert capture.prune_shots(None) == 0
