"""临时截图目录的生命周期。

回归对象：``capture_window(out_dir=None)`` 每次都会 ``mkdtemp`` 一个
``computer-use-*`` 目录，而清理逻辑过去只 ``unlink`` 图片、从不 ``rmdir``。
真机实测在 ``$TMPDIR`` 里堆了 69 个空目录（764K）——都不大，但只增不减。

这里锁三件事：
1. 我们自建的目录在截图被丢弃时必须一起消失；
2. 失败路径（截图命令报错）也不能留空目录；
3. 调用方指定的目录**永远**不删——哪怕它长得像我们的。
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from computer_use.types import ComputerUseError, ErrorCode, Rect, WindowInfo
from computer_use.vision import capture, diff


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


def _png(width: int = 32, height: int = 32) -> bytes:
    """最小合法 PNG。要比 100 字节大，不然会被「输出为空」的判定拦下。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    # 像素要足够「不可压缩」，否则 32×32 纯色也压不到 100 字节以下，
    # 会被 capture_window 当成「截图输出为空」。
    raw = b"".join(
        b"\x00" + bytes((i * 7 + 13) % 251 for i in range(width * 3)) for _ in range(height)
    )
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class _FakeTmp:
    """把 ``tempfile`` 换成「沙箱根目录」，让 mkdtemp/gettempdir 都落在 tmp_path。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.created: list[Path] = []

    def mkdtemp(self, prefix: str = "") -> str:
        d = self.root / f"{prefix}{len(self.created)}"
        d.mkdir()
        self.created.append(d)
        return str(d)

    def gettempdir(self) -> str:
        return str(self.root)


@pytest.fixture
def fake_tmp(monkeypatch, tmp_path):
    shim = _FakeTmp(tmp_path)
    monkeypatch.setattr(capture, "tempfile", shim)
    return shim


@pytest.fixture
def patched_capture(monkeypatch):
    """截图的三个外部依赖：权限、窗口查询、screencapture 命令。"""
    import computer_use.permissions as perm_mod

    monkeypatch.setattr(perm_mod, "require_screen_recording", lambda: None)
    monkeypatch.setattr(
        capture, "get_window",
        lambda wid: WindowInfo(wid, 4242, "Fake", "w", Rect(100, 100, 400, 300)),
    )
    return monkeypatch


def _fake_screencapture(monkeypatch, *, payload: bytes | None):
    """payload 为 None 表示命令失败。"""

    def run(cmd, **kw):
        if payload is None:
            raise capture.subprocess.CalledProcessError(1, cmd, stderr=b"boom")
        Path(cmd[-1]).write_bytes(payload)
        return None

    monkeypatch.setattr(capture.subprocess, "run", run)


# --------------------------------------------------------------------------
# drop_shot：删除尺度
# --------------------------------------------------------------------------


def test_drop_shot_removes_file_and_owned_dir(fake_tmp):
    d = Path(fake_tmp.mkdtemp(prefix=capture.TEMP_DIR_PREFIX))
    shot = d / "win7_1.png"
    shot.write_bytes(b"x" * 16)

    capture.drop_shot(shot)

    assert not shot.exists()
    assert not d.exists(), "自建临时目录必须跟着删，否则每次截图漏一个空目录"


def test_drop_shot_keeps_foreign_dir(fake_tmp, tmp_path):
    """调用方给的 out_dir 不是我们建的：只删图片本身。"""
    caller_dir = tmp_path / "my-shots"
    caller_dir.mkdir()
    shot = caller_dir / "win7_1.png"
    shot.write_bytes(b"x" * 16)

    capture.drop_shot(shot)

    assert not shot.exists()
    assert caller_dir.exists(), "调用方目录不能被删"


def test_drop_shot_keeps_owned_dir_that_is_not_empty(fake_tmp):
    """名字像我们的但里面还有别人放的东西：删目录会连带删别人的文件，不能做。"""
    d = Path(fake_tmp.mkdtemp(prefix=capture.TEMP_DIR_PREFIX))
    shot = d / "win7_1.png"
    shot.write_bytes(b"x" * 16)
    (d / "keep.txt").write_text("user data")

    capture.drop_shot(shot)

    assert not shot.exists()
    assert d.exists() and (d / "keep.txt").exists()


def test_drop_shot_tolerates_missing_file(fake_tmp):
    capture.drop_shot(fake_tmp.root / "nope" / "win1_1.png")


# --------------------------------------------------------------------------
# capture_window：成功 / 失败都不留目录
# --------------------------------------------------------------------------


def test_capture_window_self_made_dir_dies_with_the_shot(fake_tmp, patched_capture):
    _fake_screencapture(patched_capture, payload=_png())

    cap = capture.capture_window(7)

    assert cap.path.exists()
    assert cap.path.parent.parent == fake_tmp.root
    # 交给调用方之前必须还在（否则模型读不到图）
    assert cap.path.parent.exists()

    capture.drop_shot(cap.path)
    assert not cap.path.parent.exists()
    assert list(fake_tmp.root.iterdir()) == []


def test_diff_window_capture_failure_does_not_leak_baseline(
    fake_tmp, patched_capture, monkeypatch
):
    """验证模式下：先拍成了基准图、第二次截图失败。

    旧写法在异常分支直接 return ``unknown=True``，而基准图从来没交给
    调用方（它在本地变量里），于是 PNG 和临时目录都留在了磁盘上。
    """
    calls = {"n": 0}

    def run(cmd, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            Path(cmd[-1]).write_bytes(_png())
            return None
        raise capture.subprocess.CalledProcessError(1, cmd, stderr=b"boom")

    monkeypatch.setattr(capture.subprocess, "run", run)
    # 采样替身：免得跑 sips
    monkeypatch.setattr(diff, "_sample_pixels", lambda path, size: [0] * (size * size))

    res = diff.diff_window(7, settle_sec=0, size=4)

    assert res.unknown is True
    assert list(fake_tmp.root.iterdir()) == [], "基准图失败分支不能漏文件/目录"


def test_capture_window_failure_leaves_no_empty_dir(fake_tmp, patched_capture):
    """screencapture 报错时，自建的目录过去会永久留在 $TMPDIR。"""
    _fake_screencapture(patched_capture, payload=None)

    with pytest.raises(ComputerUseError) as ei:
        capture.capture_window(7)

    assert ei.value.code == ErrorCode.INTERNAL
    assert list(fake_tmp.root.iterdir()) == [], "失败路径不能留空目录"


def test_capture_window_failure_keeps_caller_dir(fake_tmp, patched_capture, tmp_path):
    _fake_screencapture(patched_capture, payload=None)
    out = tmp_path / "shots"
    out.mkdir()

    with pytest.raises(ComputerUseError):
        capture.capture_window(7, out_dir=out)

    assert out.exists()


# --------------------------------------------------------------------------
# diff.cleanup：视觉校验的基准图同样走 drop_shot
# --------------------------------------------------------------------------


def test_diff_cleanup_removes_owned_dir(fake_tmp):
    d = Path(fake_tmp.mkdtemp(prefix=capture.TEMP_DIR_PREFIX))
    shot = d / "win7_1.png"
    shot.write_bytes(b"x" * 16)

    diff.cleanup((shot, []))

    assert not shot.exists()
    assert not d.exists()


def test_diff_cleanup_keeps_caller_dir(tmp_path):
    shot = tmp_path / "baseline.png"
    shot.write_bytes(b"x" * 16)

    diff.cleanup((shot, []))

    assert not shot.exists()
    assert tmp_path.exists()


# --------------------------------------------------------------------------
# diff_window：第二张截图失败时，第一张不能漏
# --------------------------------------------------------------------------
