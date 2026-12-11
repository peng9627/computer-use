"""窗口截图与像素 ↔ 逻辑坐标换算。

核心难点：screencapture 输出物理像素（Retina 下为 2x），
CGEvent 注入使用逻辑坐标。必须用截图实际宽度反推 scale，
不能假设固定倍数。
"""

from __future__ import annotations

import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from ..types import ComputerUseError, ErrorCode, Point, Rect, WindowInfo
from ..windows import get_window


@dataclass
class Capture:
    """一次窗口截图的结果，自带换算所需上下文。"""

    path: Path
    window: WindowInfo
    #: 物理像素宽度
    pixel_width: int
    pixel_height: int
    #: 物理像素 / 逻辑点
    scale: float
    elapsed_ms: float = 0.0

    #: 截图原点是窗口左上角（CGWindowID 模式），因此逻辑偏差为零。
    #: 若改用区域截图模式，需在此记录区域 origin。
    #: 多屏混用时 scale 必须是**窗口所在那块屏**的 scale —— 这里用像素宽度反推，
    #: 天然满足；若改用屏幕级 scale，跨屏会差一倍。

    def pixel_to_logical(self, px: float, py: float) -> Point:
        """窗口内像素坐标 → 全局逻辑坐标。"""
        return Point(
            x=self.window.bounds.x + px / self.scale,
            y=self.window.bounds.y + py / self.scale,
        )

    def logical_to_pixel(self, x: float, y: float) -> Point:
        return Point(
            x=(x - self.window.bounds.x) * self.scale,
            y=(y - self.window.bounds.y) * self.scale,
        )

    def to_dict(self) -> dict:
        return {
            "path": str(self.path),
            "window_id": self.window.window_id,
            "bounds": self.window.bounds.to_dict(),
            "pixel_size": {"width": self.pixel_width, "height": self.pixel_height},
            "scale": round(self.scale, 4),
        }


def _png_size(path: Path) -> tuple[int, int]:
    """从 PNG 头读 IHDR。只对 PNG 有效。"""
    with path.open("rb") as f:
        header = f.read(33)
    if len(header) < 33 or header[1:4] != b"PNG":
        raise ComputerUseError(ErrorCode.INTERNAL, f"{path} 不是有效 PNG")
    # IHDR: 8 字节签名 + 4 长度 + 4 类型 + 4 宽 + 4 高
    width = int.from_bytes(header[16:20], "big")
    height = int.from_bytes(header[20:24], "big")
    return width, height


def _image_size(path: Path) -> tuple[int, int]:
    """读任意格式图像的像素尺寸。

    工具面开放了 ``fmt`` 参数，传 jpeg/tiff 时若仍走 PNG 空头解析会直接报
    「不是有效 PNG」——文件明明已经生成好了。PNG 优先走零依赖的快路径，
    其余格式交给系统 ImageIO（``CGImageSourceCopyPropertiesAtIndex`` 只读元数据，
    不解码整张图，开销很小）。
    """
    try:
        return _png_size(path)
    except ComputerUseError:
        pass

    try:
        import Quartz
        from Foundation import NSURL
    except ImportError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL, "缺少 pyobjc-framework-Quartz", "pip install pyobjc-framework-Quartz"
        ) from e

    url = NSURL.fileURLWithPath_(str(path))
    src = Quartz.CGImageSourceCreateWithURL(url, None)
    if src is None:
        raise ComputerUseError(
            ErrorCode.INTERNAL, f"无法识别图像格式：{path}", "检查 screencapture 输出是否为空"
        )
    props = Quartz.CGImageSourceCopyPropertiesAtIndex(src, 0, None) or {}
    width = props.get(Quartz.kCGImagePropertyPixelWidth)
    height = props.get(Quartz.kCGImagePropertyPixelHeight)
    if not width or not height:
        raise ComputerUseError(
            ErrorCode.INTERNAL, f"图像缺少尺寸元数据：{path}", "更换 fmt=png 后重试"
        )
    return int(width), int(height)


#: 自建临时目录的前缀。``capture_window`` 没收到 ``out_dir`` 时会用它建一个
#: 一次性目录；``drop_shot`` 靠「父目录 == 系统临时目录 + 带这个前缀 + 已空」
#: 三条一起判断目录是不是我们自己建的，绝不只看名字。
TEMP_DIR_PREFIX = "computer-use-"


#: 截图保留时长（秒）。
#: 每张 Retina 窗口图动则 2~20MB，默认目录又只有一个，不清就只增不减。
#: 10 分钟足够调用方看图、算坐标、再截图验证；超时后文件已无人引用
#: （``v*`` 句柄也只活 30s，远短于这个窗口）。
SHOT_TTL_SEC = 600.0

#: 每次截图后最多删除多少个旧文件。设上限是为了避免在嵌入到巨大缓存目录时
#: 变成一次长时间目录遍历；每张新图只清一小批，累积效果一样。
SHOT_PRUNE_BATCH = 20


def prune_shots(out_dir: Path | None, ttl: float = SHOT_TTL_SEC) -> int:
    """删掉 ``out_dir`` 里超过 TTL 的截图，返回删除数量。

    只处理本模块自己产生的文件名（``win<id>_<ms>.<ext>``）：
    如果调用方把 out_dir 指向了一个公共目录，不能去删别人的文件。
    """
    if out_dir is None:
        return 0
    cutoff = time.time() - ttl
    removed = 0
    try:
        entries = list(out_dir.iterdir())
    except (OSError, FileNotFoundError):
        return 0
    for f in entries[:SHOT_PRUNE_BATCH * 5]:
        if removed >= SHOT_PRUNE_BATCH:
            break
        if not f.is_file() or not f.name.startswith("win"):
            continue
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
                removed += 1
        except OSError:
            continue
    return removed


#: screencapture 实际支持的输出格式（``-t`` 取值）。
#: 必须是白名单而不是「交给 screencapture 自己判断」：``fmt`` 会被拼进
#: 输出文件名，``png/../../x`` 这类值会把文件写到目录之外，
#: 而 screencapture 对非法 ``-t`` 的报错是空的（exit=1、不落盘），
#: 调用方只会看到「截图输出为空」并被误导去查屏幕录制权限。
ALLOWED_FORMATS: frozenset[str] = frozenset({"png", "jpeg", "jpg", "tiff"})

#: 无法作为 MCP ``Image`` 渲染的格式（``tiff`` 会被推断成
#: ``application/octet-stream``）。不禁止，但要在提示里说清后果。
_NON_RENDERABLE_FORMATS = frozenset({"tiff"})


def _is_owned_temp_dir(path: Path) -> bool:
    """``path`` 是否为本模块 ``mkdtemp`` 出来、且此刻已空的一次性目录。

    只看前缀会误删调用方自己建的 ``computer-use-xxx``：还必须确认父目录就是
    系统临时目录，并且目录已经空了（``rmdir`` 对非空目录本来就会失败，
    先判空是为了把「删不掉」变成「不尝试删」）。
    """
    try:
        if not path.name.startswith(TEMP_DIR_PREFIX):
            return False
        if path.parent.resolve() != Path(tempfile.gettempdir()).resolve():
            return False
        return not any(path.iterdir())
    except OSError:
        return False


def drop_shot(path: str | Path) -> None:
    """删掉一张截图；若它躺在我们自建的临时目录里，连目录一起删。

    为什么不能只 unlink：``out_dir=None`` 的每次截图都会新建一个目录，
    只删文件会在 ``$TMPDIR`` 里堆出成百上千个空目录（真机实测 69 个 / 764K）。
    调用方指定的 ``out_dir`` 不带我们的前缀，永远不会被这里删掉。
    """
    p = Path(path)
    try:
        p.unlink(missing_ok=True)
    except OSError:
        return
    parent = p.parent
    if _is_owned_temp_dir(parent):
        try:
            parent.rmdir()
        except OSError:
            pass  # 别人往这个目录里放了东西，删不掉是对的


def normalize_format(fmt: str | None) -> str:
    """校验并归一化截图格式。非法值直接报错，不做「尽量猜一个」。"""
    value = (fmt or "png").strip().lower()
    if value not in ALLOWED_FORMATS:
        hint = "可选：png / jpeg / jpg / tiff"
        if _NON_RENDERABLE_FORMATS & {value}:
            hint += "；tiff 无法作为图像返回给模型，仅适合本地留存"
        raise ComputerUseError(
            ErrorCode.UNRESOLVABLE,
            f"不支持的截图格式：{fmt!r}",
            hint,
        )
    return value


def capture_window(
    window_id: int,
    out_dir: Path | None = None,
    fmt: str = "png",
) -> Capture:
    """按窗口 ID 截图。

    使用 -l 参数只截该窗口，截图内容不含桌面其他部分，
    因此像素原点即窗口左上角，换算最直接。
    """
    from ..permissions import require_screen_recording

    fmt = normalize_format(fmt)
    require_screen_recording()

    win = get_window(window_id)
    target_dir = out_dir or Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX))
    target_dir.mkdir(parents=True, exist_ok=True)
    # 先清理旧图再截新的：长时间运行的会话里这一步防止磁盘被慢慢吃满。
    prune_shots(target_dir)
    out = target_dir / f"win{window_id}_{int(time.time() * 1000)}.{fmt}"

    started = time.perf_counter()
    try:
        _shoot(window_id, fmt, out)
        pw, ph = _image_size(out)
        if win.bounds.width <= 0 or win.bounds.height <= 0:
            raise ComputerUseError(ErrorCode.WINDOW_NOT_FOUND, f"窗口 {window_id} 尺寸异常")
    except ComputerUseError:
        # 没交出可用截图就不该把文件和自建目录留在磁盘上。
        # ``drop_shot`` 自带「这是不是我们的临时目录」判定，调用方给的
        # ``out_dir`` 不会被删。
        drop_shot(out)
        raise

    scale = pw / win.bounds.width

    return Capture(
        path=out,
        window=win,
        pixel_width=pw,
        pixel_height=ph,
        scale=scale,
        elapsed_ms=(time.perf_counter() - started) * 1000,
    )


def _shoot(window_id: int, fmt: str, out: Path) -> None:
    """调 ``screencapture`` 并校验落盘结果；失败全部转成 ``ComputerUseError``。"""
    try:
        subprocess.run(
            ["/usr/sbin/screencapture", "-x", "-o", "-l", str(window_id), "-t", fmt, str(out)],
            check=True,
            capture_output=True,
            timeout=15,
        )
    except subprocess.CalledProcessError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            f"截图失败：{e.stderr.decode(errors='ignore').strip() or e}",
            "检查屏幕录制权限，以及窗口是否仍在屏幕上",
        ) from e
    except subprocess.TimeoutExpired as e:
        raise ComputerUseError(ErrorCode.TIMEOUT, "截图超时") from e

    if not out.exists() or out.stat().st_size < 100:
        raise ComputerUseError(
            ErrorCode.PERMISSION_DENIED,
            "截图输出为空，通常是屏幕录制权限未授予",
            "在「系统设置 → 隐私与安全性 → 屏幕录制」中授权后重启进程",
        )


def verify_scale(cap: Capture, tolerance: float = 0.05) -> tuple[bool, str]:
    """自检：宽高缩放比是否一致。

    两者不一致说明窗口在截图期间发生尺寸变化，或存在非整数缩放
    （如外接显示器缩放档位），换算会累积误差。
    """
    if cap.window.bounds.height <= 0:
        return False, "窗口高度异常"
    s_w = cap.scale
    s_h = cap.pixel_height / cap.window.bounds.height
    if abs(s_w - s_h) / max(s_w, 1e-9) > tolerance:
        return False, f"宽向 scale={s_w:.3f} 与高向 scale={s_h:.3f} 不一致"
    if abs(s_w - 1.0) > 1e-3 and abs(s_w - 2.0) > 1e-3:
        return True, f"非整数缩放 {s_w:.3f}，请留意坐标精度"
    return True, f"scale={s_w:.3f}"


def project_bounds(cap: Capture, pixel_rect: tuple[float, float, float, float]) -> Rect:
    """视觉模型给出的窗口内像素框 → 全局逻辑坐标框。"""
    px, py, pw, ph = pixel_rect
    p1 = cap.pixel_to_logical(px, py)
    p2 = cap.pixel_to_logical(px + pw, py + ph)
    return Rect(x=p1.x, y=p1.y, width=p2.x - p1.x, height=p2.y - p1.y)