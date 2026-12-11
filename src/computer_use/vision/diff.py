"""动作前后的界面变化校验：防止「无声明偏地点了一下」。

为什么需要：坐标注入是盲打。元素已经失效、窗口刚被挤动、或者按钮就在你点击的
像素旁边 3px——动作都会返回 ``ok``，但从头到尾什么也没发生。调用方拿不到任何
负反馈，只会在后续步骤里持续失败且原因不明。

做法：动作前截图 → 动作后截图 → 逐像素比对。只看**变化区域面积占比**，不做语义
比对（语义比对需要模型，代价高且不稳定）。设计上的三个关键取舍：

1. **不引入图像库**。PNG 解码在这里是最贵的一步，但 PIL / numpy 都是重依赖，
   而项目刻意保持纯 pyobjc。这里走 ``sips``（系统自带）把截图降采样成
   小尺寸 TIFF 再读原始像素——降采样本身就起到「去噪」作用：光标闪烁、
   subpixel 抗锯齿、动画首帧这类 1~2px 的扰动会被平均掉。
2. **判定「没变化」要保守**。误报「没反应」会让调用方重复点击危险按钮，
   所以阈值不能低；同时把「截图失败」与「确实没变」分开报告，不能混为一谈。
3. **不阻塞主流程**。校验默认由调用方显式请求（``verify=True``），
   它要花两次截图的时间（实测 ~120ms/次），不该默认加到每次点击上。
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from ..types import ComputerUseError, ErrorCode

#: 降采样后的比对尺寸。48×48 已足够区分「界面变了」与「界面没变」，
#: 同时让单次比对成本固定在常数级，与窗口大小无关。
DEFAULT_SAMPLE = 48

#: 单像素通道差超过这个值才算「这个像素变了」。抗锯齿与 GPG 渲染抖动在降采样后
#: 通常落在 ±6 以内；真正的内容替换（文字/按钮/弹窗）会远超 8。
PIXEL_DELTA = 12

#: sips 采样超时。正常窗口 <200ms；超时通常意味着窗口含受保护内容。
SIPS_TIMEOUT_SEC = 8

#: 变化像素占比超过这个值判定为「界面有变化」。0.2% 对应 48×48 上的约 5 个像素，
#: 能抓到「弹出一个菜单」，又不会被光标包络/阴影重绘误判。
DEFAULT_CHANGE_RATIO = 0.002


@dataclass
class DiffResult:
    changed: bool
    #: 变化像素占全部像素的比例
    ratio: float
    sample: int
    #: 截图本身的耗时（两次合计）
    capture_ms: float
    #: 是否因为截图失败而退化成「未知」。未知 ≠ 没变化。
    unknown: bool = False
    note: str = ""

    def to_dict(self) -> dict:
        d = {
            "changed": self.changed,
            "change_ratio": round(self.ratio, 5),
            "sample": self.sample,
            "capture_ms": round(self.capture_ms, 1),
        }
        if self.unknown:
            d["unknown"] = True
        if self.note:
            d["note"] = self.note
        return d


def _tiff_luma(raw: bytes, max_pixels: int) -> list[int]:
    """从一个 TIFF 字节串里取出亮度采样，返回长度 ≤ max_pixels 的列表。

    这里的坑（真机踩过，务必别再踩回「取文件尾部固定长度」的写法）：
    本机 ``sips`` 输出的是带 ICC profile 的 TIFF——文件末尾 3.3KB 是
    ``ICC Profile`` 标签的数据，而像素条在头部附近（StripOffsets=38）。
    「取尾部 size*size*4 字节」完全落进 ICC 数据里：两份 ICC 完全相同，
    于是**任何两张图都被判定为没变化**，静帧、打字、翻页全是 0。

    正确做法是解析 IFD。只支持单条 strip（sips 的降采样输出就是这个形态）、
    未压缩、无预测器、3 或 4 通道 8bit 的图；遇到别的形态退回 3 通道假设，
    但绝不再用「文件尾部」定位。
    """
    if len(raw) < 8:
        raise ComputerUseError(ErrorCode.INTERNAL, "截图采样结果尺寸异常")
    bo = ">" if raw[:2] == b"MM" else "<"
    ifd = int.from_bytes(raw[4:8], "big" if bo == ">" else "little")

    def entry(tag_want: int) -> tuple[int, int, bytes]:
        if ifd + 2 > len(raw):
            raise ComputerUseError(ErrorCode.INTERNAL, "截图采样结果尺寸异常")
        count = int.from_bytes(raw[ifd : ifd + 2], "big" if bo == ">" else "little")
        for i in range(count):
            off = ifd + 2 + i * 12
            if off + 12 > len(raw):
                break
            tag = int.from_bytes(raw[off : off + 2], "big" if bo == ">" else "little")
            if tag == tag_want:
                typ = int.from_bytes(raw[off + 2 : off + 4], "big" if bo == ">" else "little")
                cnt = int.from_bytes(raw[off + 4 : off + 8], "big" if bo == ">" else "little")
                return typ, cnt, raw[off + 8 : off + 12]
        raise ComputerUseError(ErrorCode.INTERNAL, f"TIFF 缺少标签 {tag_want}")

    def scalar(tag: int, default: int) -> int:
        # type 3 = SHORT（值在 4 字节槽的前两字节）：按「值槽而非整槽」读。
        # 旧代码把整槽当 uint32 解，宽度会读成 3145728 —— 这是本机实测的错值。
        try:
            _, _, slot = entry(tag)
        except ComputerUseError:
            return default
        return int.from_bytes(slot[:2], "big" if bo == ">" else "little")

    try:
        width = scalar(256, 0)
        height = scalar(257, 0)
        spp = scalar(277, 3)
        _, _, slot = entry(273)  # StripOffsets 是 LONG，直接取整槽
        strip_off = int.from_bytes(slot, "big" if bo == ">" else "little")
        _, _, slot = entry(279)  # StripByteCounts
        strip_len = int.from_bytes(slot, "big" if bo == ">" else "little")
    except ComputerUseError:
        # 解析失败绝不静默返回空列表（空列表会被比较逻辑当成"无变化"）。
        raise

    if spp not in (3, 4):
        spp = 3
    body = raw[strip_off : strip_off + strip_len]
    if len(body) < width * height * spp:
        raise ComputerUseError(ErrorCode.INTERNAL, "截图采样结果尺寸异常")

    # 只要亮度：alpha 在未压缩 RGBA 里经常是常量，带上它纯属浪费比较预算。
    # 取 G 通道（人眼最敏感且对色彩抖动最不敏感）。
    total = width * height
    luma = [body[i * spp + 1] for i in range(total)]
    if total <= max_pixels:
        return luma
    # 尺寸兜底：sips 没按请求降采样时，等距抽稀，保证长度可预期。
    step = total / max_pixels
    return [luma[int(i * step)] for i in range(max_pixels)]


def _sample_pixels(path: Path, size: int) -> list[int]:
    """把截图降采样成 ``size*size`` 个亮度采样值。"""
    from .. import platform as plat

    if plat.WINDOWS:
        return _sample_pixels_win(path, size)
    return _sample_pixels_mac(path, size)


def _sample_pixels_mac(path: Path, size: int) -> list[int]:
    """用 sips 把 PNG 降采样成 size×size TIFF，再取亮度采样。

    为什么不是直接 ``sips -s format png``：还要再解 PNG。转 TIFF（未压缩、
    每通道 8bit）后像素条是裸数据，解析 IFD 即可，无需额外依赖。
    """
    out = path.with_suffix(".sample.tiff")
    try:
        subprocess.run(
            ["/usr/bin/sips", "-s", "format", "tiff", "-z", str(size), str(size), str(path), "--out", str(out)],
            check=True,
            capture_output=True,
            timeout=SIPS_TIMEOUT_SEC,
        )
        raw = out.read_bytes()
    except subprocess.TimeoutExpired as e:
        # sips 在窗口含受保护内容（视频/DRM）时会挂住。这里必须用
        # TimeoutExpired 分支单独处理：它**不是** CalledProcessError 的子类，
        # 不会被下面两个 except 捕到，而且 ``str(e)`` 里带路径，旧写法会露出敏感路径。
        raise ComputerUseError(
            ErrorCode.TIMEOUT, f"截图采样超时（>{SIPS_TIMEOUT_SEC}s）", "窗口内容可能导致 sips 挂起"
        ) from e
    except (subprocess.CalledProcessError, OSError) as e:
        raise ComputerUseError(ErrorCode.INTERNAL, "截图采样失败") from e
    finally:
        out.unlink(missing_ok=True)

    return _tiff_luma(raw, size * size)


def _png_rows(data: bytes) -> tuple[int, int, int, list[bytes]]:
    """解 PNG 到「未压缩行」，返回 (宽, 高, 通道数, 行列表)。

    只支持 8bit 非隔行的 RGB/RGBA/灰度——本模块只处理我们自己用 PrintWindow 写
    出的图，可控。遇到其它形态直接报错，而不是猜一个像素格式得到垃圾采样。
    """
    import zlib

    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ComputerUseError(ErrorCode.INTERNAL, "截图不是有效 PNG")
    pos = 8
    width = height = bitdepth = colortype = interlace = 0
    idat = bytearray()
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = data[pos + 4 : pos + 8]
        body = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width = int.from_bytes(body[0:4], "big")
            height = int.from_bytes(body[4:8], "big")
            bitdepth = body[8]
            colortype = body[9]
            interlace = body[12]
        elif ctype == b"IDAT":
            idat.extend(body)
        elif ctype == b"IEND":
            break
    if not width or not height:
        raise ComputerUseError(ErrorCode.INTERNAL, "PNG 缺少 IHDR")
    if bitdepth != 8 or interlace != 0 or colortype not in (0, 2, 4, 6):
        raise ComputerUseError(
            ErrorCode.INTERNAL, "截图 PNG 格式不受支持（需 8bit 非隔行）", "改用 fmt=png 重新截图"
        )
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[colortype]

    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    rows: list[bytes] = []
    prev = bytes(stride)
    p = 0
    for _ in range(height):
        ftype = raw[p]
        line = bytearray(raw[p + 1 : p + 1 + stride])
        p += 1 + stride
        if ftype == 0:
            pass
        elif ftype == 1:  # Sub
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                pred = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pred) & 0xFF
        else:
            raise ComputerUseError(ErrorCode.INTERNAL, f"PNG 行滤波器类型无效：{ftype}")
        rows.append(bytes(line))
        prev = bytes(line)
    return width, height, channels, rows


def _sample_pixels_win(path: Path, size: int) -> list[int]:
    """Windows 上的亮度采样：自己解 PNG，再等距抽稀到 ``size*size``。

    Windows 没有 sips，也不引 Pillow；PNG 的解码只需 zlib + 五种行滤波的逆变换，
    就在 :func:`_png_rows` 里。降采样用「点采样」而不是区域平均：目标只是判断
    “有没有变”，点采样对大面积变化（弹窗、文本）完全够用，且不用额外做除法。
    """
    try:
        data = path.read_bytes()
    except OSError as e:
        raise ComputerUseError(ErrorCode.INTERNAL, "截图读取失败") from e

    width, height, channels, rows = _png_rows(data)

    def luma_at(x: int, y: int) -> int:
        line = rows[y]
        base = x * channels
        if channels >= 3:
            # 取 G 通道，与 mac 路径保持一致的口径
            return line[base + 1]
        return line[base]

    total = size * size
    out: list[int] = []
    for i in range(total):
        # 目标网格上的等距点
        gx = i % size
        gy = i // size
        x = min(width - 1, (gx * width) // size)
        y = min(height - 1, (gy * height) // size)
        out.append(luma_at(x, y))
    return out


def compare_samples(a: list[int], b: list[int], pixel_delta: int = PIXEL_DELTA) -> tuple[float, int]:
    """返回 (变化比例, 总像素数)。两图必须等长。"""
    if not a or len(a) != len(b):
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            f"采样长度不一致：{len(a)} vs {len(b)}",
            "窗口尺寸可能在两次截图之间发生变化",
        )
    diff = sum(1 for x, y in zip(a, b) if abs(x - y) > pixel_delta)
    return diff / len(a), len(a)


def snapshot(window_id: int, size: int = DEFAULT_SAMPLE, out_dir: Path | None = None) -> tuple[Path, list[int]]:
    """截一张图并采样。返回 (临时文件路径, 采样像素)；临时文件由调用方清理。"""
    from .capture import capture_window

    cap = capture_window(window_id, out_dir=out_dir)
    return cap.path, _sample_pixels(cap.path, size)


def _dispose(path: Path) -> None:
    """删掉采样用过的临时截图（若躺在我们自建的临时目录里，连目录一起）。"""
    from .capture import drop_shot

    drop_shot(path)


def diff_window(
    window_id: int,
    settle_sec: float = 0.12,
    size: int = DEFAULT_SAMPLE,
    change_ratio: float = DEFAULT_CHANGE_RATIO,
    before: tuple[Path, list[int]] | None = None,
) -> DiffResult:
    """截一次图与 ``before`` 比对；没传 ``before`` 就现截一张。

    ``settle_sec`` 是动作后的等待时间：界面有动画，立刻截图通常抓到中间帧，
    反而更容易判定为"变了"。0.12s 在实测里能跳过绝大多数 100ms 内的过渡。
    """
    started = time.perf_counter()
    owns_before = before is None
    try:
        if before is None:
            before = snapshot(window_id, size)
        else:
            time.sleep(settle_sec)
        after = snapshot(window_id, size)
    except ComputerUseError as e:
        # 第一张拍成了、第二张失败：基准图（及其自建目录）也要收。
        # 不手的话“每次截图失败漏一份 PNG + 一个目录”，正是这个模块
        # 一直在清的东西。
        if owns_before and before is not None:
            _dispose(before[0])
        return DiffResult(
            changed=False, ratio=0.0, sample=size,
            capture_ms=(time.perf_counter() - started) * 1000,
            unknown=True, note=f"截图失败，无法判断界面是否变化：{e.message}",
        )

    ratio, _ = compare_samples(before[1], after[1])
    # 临时截图不清理会每次动作泄漏两份 PNG（几百 KB ~ 数 MB）。
    # 自拍的 before 与 after 都要删；外面传进来的 before 由调用方自己删。
    _dispose(after[0])
    if owns_before:
        _dispose(before[0])
    return DiffResult(
        changed=ratio > change_ratio,
        ratio=ratio,
        sample=size,
        capture_ms=(time.perf_counter() - started) * 1000,
    )


def take_before(window_id: int, size: int = DEFAULT_SAMPLE) -> tuple[Path, list[int]] | None:
    """动作前取基准图。截图失败返回 None（调用方据此跳过校验，而不是让动作失败）。"""
    try:
        return snapshot(window_id, size)
    except ComputerUseError:
        return None


def cleanup(before) -> None:
    """释放 ``take_before`` 得到的基准图。

    不能只 ``unlink``：``snapshot`` 不传 ``out_dir`` 时每次都 ``mkdtemp``，
    只删文件会在 ``$TMPDIR`` 里留下一个空目录（真机实测堆到了 69 个）。
    ``drop_shot`` 只删「系统临时目录下、带我们前缀、且已空」的目录，
    调用方指定过的目录不会被误删。
    """
    if before is None:
        return
    from .capture import drop_shot

    drop_shot(before[0])


def compare_dumps(path_a: str | Path, path_b: str | Path, size: int = DEFAULT_SAMPLE) -> DiffResult:
    """离线比对两张已有截图（用于单测与事后复盘）。"""
    started = time.perf_counter()
    a = _sample_pixels(Path(path_a), size)
    b = _sample_pixels(Path(path_b), size)
    ratio, _ = compare_samples(a, b)
    return DiffResult(
        changed=ratio > DEFAULT_CHANGE_RATIO,
        ratio=ratio,
        sample=size,
        capture_ms=(time.perf_counter() - started) * 1000,
    )


__all__ = [
    "DiffResult",
    "compare_dumps",
    "compare_samples",
    "diff_window",
    "snapshot",
    "take_before",
    "cleanup",
    "DEFAULT_SAMPLE",
    "DEFAULT_CHANGE_RATIO",
    "PIXEL_DELTA",
]
