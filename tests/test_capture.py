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
from computer_use.types import ComputerUseError, Rect, WindowInfo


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


def test_prune_shots_enforces_watermark_by_mtime(tmp_path):
    """TTL 兜不住长会话：都在有效期内时也要按水位删最旧的。

    8 张新图 + 水位 3 → 必须留下最新的 3 张，而且留下的得是
    "对的那 3 张"（按 mtime 判断，不是按文件名或目录顺序）。
    """
    files = [_touch(tmp_path / f"win1_{i}.png", 100 - i) for i in range(8)]
    # 文件名升序 == mtime 升序，但目录顺序不保证，先洗一下顺序。
    assert capture.prune_shots(tmp_path, max_files=3) == 5
    alive = sorted(f.name for f in tmp_path.iterdir())
    assert alive == sorted(f.name for f in files[-3:])


def test_prune_shots_watermark_ignores_directory_order(tmp_path):
    """最老的文件必须能被删掉，而不是"看目录前 N 个"。

    ``iterdir`` 顺序由文件系统决定；只看头部会让最老的一批永远轮不到。
    这里让文件名顺序与 mtime 顺序完全相反：最老的是 ``win1_999``。
    """
    oldest = _touch(tmp_path / "win1_999.png", 500)
    for i in range(4):
        _touch(tmp_path / f"win1_{i:03d}.png", 10)
    assert capture.prune_shots(tmp_path, max_files=2) == 3
    assert not oldest.exists(), "最老的文件必须在被删之列"


def test_prune_shots_watermark_never_touches_foreign_files(tmp_path):
    """水位清理更不能碰别人的文件，即使目录里塞满了它。"""
    foreign = _touch(tmp_path / "notes.txt", 100)
    for i in range(5):
        _touch(tmp_path / f"win1_{i}.png", 100 - i)
    assert capture.prune_shots(tmp_path, max_files=1) == 4
    assert foreign.exists()


def test_prune_shots_watermark_respects_batch_limit(tmp_path):
    """水位清理同样受单次上限约束，剩下的留到下次截图再清。"""
    total = capture.SHOT_PRUNE_BATCH + 15
    for i in range(total):
        _touch(tmp_path / f"win1_{i}.png", total - i)
    removed = capture.prune_shots(tmp_path, max_files=1)
    assert removed == capture.SHOT_PRUNE_BATCH
    assert len(list(tmp_path.iterdir())) == total - capture.SHOT_PRUNE_BATCH


# --------------------------------------------------------------------------
# macOS 快路径：CG 直取 + 失败回退
# --------------------------------------------------------------------------


@pytest.mark.skipif(not _has_quartz(), reason="缺少 pyobjc（离线环境）")
def test_mac_fast_path_beats_subprocess_and_keeps_scale(tmp_path, monkeypatch):
    """快路径必须真的省时间，且像素宽/逻辑宽仍能反推出正确 scale。

    这是唯一一条把「快」和「对」绑在一起的用例：只测快会放过 scale 错，
    只测对会放过回退悄悄失效。

    选窗口有讲究：快路径的优势集中在**小窗口**（抓图近乎免费，省下的是
    子进程启动），大窗口两端都被 PNG 编码主导，比值会接近 1。实测计算器
    232x321 是 21ms vs 157ms，Antigravity 1680x1025 是 173ms vs 261ms。
    取 3 次最小值而不是单次：单次测时在负载下会把快路径测成慢的。
    """
    import Quartz

    win = None
    for w in Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
    ):
        width = (w.get("kCGWindowBounds") or {}).get("Width", 0)
        if w.get("kCGWindowLayer") == 0 and 200 <= width <= 900:
            win = w
            break
    if win is None:
        pytest.skip("没有大小合适、可截图的窗口")

    wid = win["kCGWindowNumber"]
    monkeypatch.setattr(capture, "prune_shots", lambda *a, **k: 0)

    def best(force_cli: bool):
        monkeypatch.setattr(capture, "_FORCE_CLI_CAPTURE", force_cli)
        caps = [capture.capture_window(wid, out_dir=tmp_path, fmt="png") for _ in range(3)]
        return min(caps, key=lambda c: c.elapsed_ms)

    fast = best(False)
    slow = best(True)

    assert (fast.pixel_width, fast.pixel_height) == (slow.pixel_width, slow.pixel_height)
    assert abs(fast.scale - slow.scale) < 1e-6
    assert fast.elapsed_ms < slow.elapsed_ms, (
        f"快路径没有更快（{fast.elapsed_ms:.0f}ms vs {slow.elapsed_ms:.0f}ms），"
        "说明它其实走了回退"
    )
    assert capture.verify_scale(fast)[0]


@pytest.mark.skipif(not _has_quartz(), reason="缺少 pyobjc（离线环境）")
def test_blank_image_is_rejected_and_falls_back(monkeypatch, tmp_path):
    """纯色图必须被判为「没拍到内容」并退回子进程。

    macOS 15 对未授权/受保护窗口返回的是「尺寸正确、内容全黑」的图而不是 nil。
    只有体积检查挡不住它（纯黑 3360x2050 的 PNG 有 122KB）。
    """
    import Quartz

    space = Quartz.CGColorSpaceCreateDeviceRGB()
    ctx = Quartz.CGBitmapContextCreate(None, 64, 64, 8, 64 * 4, space,
                                       Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextSetRGBFillColor(ctx, 0, 0, 0, 1)
    Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, 64, 64))
    assert capture._is_blank(Quartz.CGBitmapContextCreateImage(ctx))

    called = []
    monkeypatch.setattr(capture, "_shoot_mac_cg", lambda *a: called.append("cg") or False)
    monkeypatch.setattr(capture, "_shoot_mac_cli", lambda *a: called.append("cli"))
    capture._shoot_mac(1, "png", tmp_path / "x.png")
    assert called == ["cg", "cli"], "快路径失败必须回退到子进程"


# --------------------------------------------------------------------------
# 尺寸上限（max_dimension）
# --------------------------------------------------------------------------


def test_normalize_max_dimension_off_and_passthrough():
    assert capture.normalize_max_dimension(None) == 0
    assert capture.normalize_max_dimension(0) == 0
    assert capture.normalize_max_dimension(1280) == 1280
    # 数值型字符串也接受：MCP 客户端经常把数字序列化成字符串
    assert capture.normalize_max_dimension("1600") == 1600


@pytest.mark.parametrize("bad", [True, False, 1, -1280, capture.MIN_MAX_DIMENSION - 1, "abc"])
def test_normalize_max_dimension_rejects(bad):
    """拒绝而不是钳位：静默改参数会让调用方以为降采样生效了。"""
    with pytest.raises(ComputerUseError) as ei:
        capture.normalize_max_dimension(bad)
    assert "max_dimension" in ei.value.message


def test_max_dimension_applied_distinguishes_no_scaling_from_unsupported():
    """「本来就没超」与「做不到」必须能区分开：前者安静，后者要告警。"""
    win = WindowInfo(1, 2, "App", "t", Rect(0, 0, 400, 300))

    # 1) 未超限：没有降采样，约束成立
    small = capture.Capture(Path("a.png"), win, 800, 600, 2.0,
                            native_width=800, native_height=600, max_dimension=1280)
    assert not small.downscaled
    assert small.max_dimension_applied
    assert "native_pixel_size" not in small.to_dict()

    # 2) 超限且已缩：约束成立，且如实报出原始尺寸
    shrunk = capture.Capture(Path("b.png"), win, 1280, 960, 3.2,
                             native_width=3360, native_height=2520, max_dimension=1280)
    assert shrunk.downscaled
    assert shrunk.max_dimension_applied
    d = shrunk.to_dict()
    assert d["native_pixel_size"] == {"width": 3360, "height": 2520}
    assert d["scale"] == 3.2 and d["native_scale"] == 8.4
    assert "max_dimension_note" not in d

    # 3) 路径不支持缩放：约束不成立，必须带 note 而不是沉默
    unsupported = capture.Capture(Path("c.png"), win, 3360, 2520, 8.4,
                                  native_width=3360, native_height=2520, max_dimension=1280)
    assert not unsupported.downscaled
    assert not unsupported.max_dimension_applied
    assert "无法缩放" in unsupported.to_dict()["max_dimension_note"]


def test_default_capture_dict_is_byte_identical_to_old_shape():
    """默认档不许多出任何字段：老调用方的断言与缓存不能因新增参数变化。"""
    win = WindowInfo(1, 2, "App", "t", Rect(0, 0, 400, 300))
    cap = capture.Capture(Path("a.png"), win, 800, 600, 2.0)
    assert set(cap.to_dict()) == {"path", "window_id", "bounds", "pixel_size", "scale"}


def test_capture_window_validates_max_dimension_before_touching_disk(tmp_path, monkeypatch):
    """非法上限必须在截大图之前报错，否则白付一次全尺寸编码。"""
    import computer_use.vision.capture as cap_mod

    touched = []
    monkeypatch.setattr(cap_mod, "get_window", lambda wid: touched.append("win"))
    monkeypatch.setattr(cap_mod, "_shoot", lambda *a: touched.append("shoot"))

    with pytest.raises(ComputerUseError):
        capture.capture_window(1, out_dir=tmp_path, max_dimension=8)
    assert touched == []


@pytest.mark.skipif(not _has_quartz(), reason="缺少 pyobjc（离线环境）")
def test_mac_fast_path_honours_max_dimension_and_keeps_conversion(tmp_path, monkeypatch):
    """降采样后必须满足两条不变量：长边 ≤ 上限，且 pixel/scale 换算仍准。

    只测尺寸会放过 scale 没跟着变（坐标系统性偏小）；只测 scale 会放过
    参数根本没生效（图没小，白花带宽）。
    """
    import Quartz

    win_info = None
    for w in Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID
    ):
        bounds = w.get("kCGWindowBounds") or {}
        if w.get("kCGWindowLayer") == 0 and bounds.get("Width", 0) > 900:
            win_info = w
            break
    if win_info is None:
        pytest.skip("没有足够大的窗口可做降采样验证")

    monkeypatch.setattr(capture, "prune_shots", lambda *a, **k: 0)
    monkeypatch.setattr(capture, "_FORCE_CLI_CAPTURE", False)
    wid = win_info["kCGWindowNumber"]

    native = capture.capture_window(wid, out_dir=tmp_path, fmt="png")
    limit = max(64, max(native.pixel_width, native.pixel_height) // 2)
    shrunk = capture.capture_window(wid, out_dir=tmp_path, fmt="png", max_dimension=limit)

    assert max(shrunk.pixel_width, shrunk.pixel_height) <= limit
    assert shrunk.downscaled
    # 换算不变量：图像像素 / 逻辑点 = 输出图宽 / 窗口逻辑宽
    assert abs(shrunk.scale - shrunk.pixel_width / shrunk.window.bounds.width) < 1e-6
    mid = shrunk.pixel_to_logical(shrunk.pixel_width / 2, shrunk.pixel_height / 2)
    assert abs(mid.x - (shrunk.window.bounds.x + shrunk.window.bounds.width / 2)) < 1.0
    assert abs(mid.y - (shrunk.window.bounds.y + shrunk.window.bounds.height / 2)) < 1.0
