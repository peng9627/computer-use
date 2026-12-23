"""窗口截图与像素 ↔ 逻辑坐标换算。

核心难点：截图是**物理像素**，而坐标注入用的是平台坐标系：

* macOS：screencapture 输出物理像素（Retina 下为 2x），CGEvent 注入用逻辑 point；
* Windows：PrintWindow 输出物理像素，SendInput 也用物理像素，scale 恒为 1。

两者都不假设固定倍率：一律用截图实际宽度反推 scale。
"""

from __future__ import annotations

import struct
import subprocess
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..types import ComputerUseError, ErrorCode, Point, Rect, WindowInfo
from ..windows import get_window


def pixel_to_logical(bounds: Rect, scale: float, px: float, py: float) -> Point:
    """窗口内像素 → 全局逻辑点。``Capture.pixel_to_logical`` 的唯一实现。

    单独抽成函数是为了让「只拿到窗口与 scale、没有截图对象」的路径
    （``register_points(pixel=True, scale=...)``）复用同一份换算，
    避免两份除法各自漂移——坐标差 0.5pt 就足以点错相邻控件。
    """
    return Point(x=bounds.x + px / scale, y=bounds.y + py / scale)


@dataclass
class Capture:
    """一次窗口截图的结果，自带换算所需上下文。"""

    path: Path
    window: WindowInfo
    #: 输出图的像素宽度（若降采样过，这是降采样后的值）
    pixel_width: int
    pixel_height: int
    #: 输出图像素 / 逻辑点。**永远由实际文件宽反推**，因此降采样后自动变小，
    #: 换算公式 ``global = origin + pixel / scale`` 对模型看到的那张图恒成立。
    scale: float
    elapsed_ms: float = 0.0
    #: 降采样前的物理像素尺寸。未降采样时与 ``pixel_width/height`` 相同。
    #: 分开放是因为两者语义不同：``scale`` 服务于坐标换算，
    #: ``native_scale`` 才是设备倍率（判断 Retina / 跨屏一致性用它）。
    native_width: int = 0
    native_height: int = 0
    #: 调用方请求的尺寸上限；0 表示没提这个要求。
    #: 实际是否缩下来了由 ``downscaled`` 判断——两者不等说明这条降采样规则
    #: 在这条路径上做不到（例如 Windows 的 GDI 路径），此时必须如实告诉调用方，
    #: 而不是让它以为参数生效了、白白按缩小后的坐标去换算。
    max_dimension: int = 0
    #: 窗口是否完整落在一块显示器上。False 时这张图的像素与逻辑宽度不是同一个
    #: 比例（窗口被裁掉一部分），按它换算会让所有坐标系统性偏移，因此属于
    #: fail-closed 条件：不能交出图，也不能用它换算。
    #: 显示器枚举本身不可用时保持 True（那是环境缺能力，不是几何异常）。
    geometry_ok: bool = True
    #: ``geometry_ok=False`` 时的成因说明（没完整落屏 / 与所有屏都不相交）。
    geometry_note: str = ""
    #: 实际成图范围，使用全局逻辑坐标。空值代表整窗。
    region: Rect | None = None

    @property
    def image_bounds(self) -> Rect:
        return self.region or self.window.bounds

    def pixel_to_logical(self, px: float, py: float) -> Point:
        """以成图区域的左上角为原点，换算为全局逻辑坐标。"""
        return pixel_to_logical(self.image_bounds, self.scale, px, py)

    def logical_to_pixel(self, x: float, y: float) -> Point:
        return Point(
            x=(x - self.image_bounds.x) * self.scale,
            y=(y - self.image_bounds.y) * self.scale,
        )

    @property
    def downscaled(self) -> bool:
        return self.native_width > 0 and self.native_width != self.pixel_width

    @property
    def native_scale(self) -> float:
        """设备倍率（像素/点）。降采样后仍报告真实设备倍率。"""
        if self.native_width and self.image_bounds.width > 0:
            return self.native_width / self.image_bounds.width
        return self.scale

    @property
    def max_dimension_applied(self) -> bool:
        """请求的尺寸约束是否真的成立（不是「有没有缩放」，而是「长边够不够小」）。

        两者分开是因为「窗口本来就只有 800 宽、要求 ≤1280」时没有缩放但约束成立，
        而「Windows GDI 路径无法缩放、原图 3360 宽」时约束不成立。
        调用方只需要后者被明确告知。
        """
        if not self.max_dimension:
            return True
        return max(self.pixel_width, self.pixel_height) <= self.max_dimension

    def to_dict(self) -> dict:
        d: dict[str, Any] = {
            "path": str(self.path),
            "window_id": self.window.window_id,
            "bounds": self.image_bounds.to_dict(),
            "pixel_size": {"width": self.pixel_width, "height": self.pixel_height},
            "scale": round(self.scale, 4),
        }
        # 只有真的动过尺寸才多说两句：默认档位下输出与旧版逐字节相同。
        if self.downscaled:
            d["native_pixel_size"] = {
                "width": self.native_width,
                "height": self.native_height,
            }
            d["native_scale"] = round(self.native_scale, 4)
        if self.max_dimension:
            d["max_dimension"] = self.max_dimension
            d["max_dimension_applied"] = self.max_dimension_applied
            if not self.max_dimension_applied:
                # 不静默：调用方按「图最多 1280」估算了坐标，实际拿到的却是原图。
                d["max_dimension_note"] = (
                    "这条截图路径无法缩放（Windows GDI 位图、或 macOS 回退到 "
                    "screencapture 子进程）；pixel_size 仍是原始像素，请按它换算。"
                )
        if not self.geometry_ok:
            # 仅异常时出现：正常档位下输出与旧版逐字节相同。
            d["geometry"] = {"ok": False, "note": self.geometry_note}
        return d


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


def _tiff_size(data: bytes) -> tuple[int, int] | None:
    """读 TIFF 头里的 ImageWidth(256) / ImageLength(257)。

    Windows 图片与文档打印可能直接给 TIFF，而 Windows 上没有 ImageIO，
    这里只解析 IFD 找两个尺寸标签，不解码像素。
    """
    if len(data) < 8 or data[:2] not in (b"II", b"MM"):
        return None
    endian = "<" if data[:2] == b"II" else ">"
    ifd_off = struct.unpack_from(endian + "I", data, 4)[0]
    if ifd_off + 2 > len(data):
        return None
    count = struct.unpack_from(endian + "H", data, ifd_off)[0]
    width = height = None
    for i in range(count):
        base = ifd_off + 2 + i * 12
        if base + 12 > len(data):
            break
        tag, typ, _n = struct.unpack_from(endian + "HHI", data, base)
        if typ == 3:  # SHORT
            value = struct.unpack_from(endian + "H", data, base + 8)[0]
        elif typ == 4:  # LONG
            value = struct.unpack_from(endian + "I", data, base + 8)[0]
        else:
            continue
        if tag == 256:
            width = value
        elif tag == 257:
            height = value
    if width and height:
        return int(width), int(height)
    return None


def _image_size(path: Path) -> tuple[int, int]:
    """读任意格式图像的像素尺寸。

    工具面开放了 ``fmt`` 参数，传 jpeg/tiff 时若仍走 PNG 空头解析会直接报
    「不是有效 PNG」——文件明明已经生成好了。PNG 与 TIFF 走零依赖的头部解析，
    其余格式在 macOS 上交给系统 ImageIO（只读元数据，不解码整张图）。
    """
    try:
        return _png_size(path)
    except ComputerUseError:
        pass

    try:
        data = path.read_bytes()
    except OSError as e:
        raise ComputerUseError(ErrorCode.INTERNAL, f"无法读取截图文件：{path}") from e
    tiff = _tiff_size(data)
    if tiff is not None:
        return tiff

    try:
        import Quartz
        from Foundation import NSURL
    except ImportError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            f"无法识别图像格式：{path.name}",
            "本平台只支持 png / tiff 的尺寸解析，请改用 fmt=png",
        ) from e

    url = NSURL.fileURLWithPath_(str(path))
    src = Quartz.CGImageSourceCreateWithURL(url, None)
    if src is None:
        raise ComputerUseError(ErrorCode.INTERNAL, f"无法识别图像格式：{path}", "更换 fmt=png 后重试")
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

#: 目录里最多保留多少张本报的截图（不看 TTL 的硬水位）。
#: TTL 单独用不够：看图的会话是连绫的，每张都“刚刚生成”，600 秒内可以
#: 积累上百张 Retina 原图（单张 2~20MB）。到水位就按 mtime 从旧到新删，
#: 保证目录大小有上限。200 张对应一般会话的 20 次截图 × 几次重拍。
SHOT_MAX_FILES = 200


def prune_shots(
    out_dir: Path | None, ttl: float = SHOT_TTL_SEC, max_files: int = SHOT_MAX_FILES
) -> int:
    """删掉 ``out_dir`` 里过期或超水位的截图，返回删除数量。

    只处理本模块自己产生的文件名（``win<id>_<ms>.<ext>``）：
    如果调用方把 out_dir 指向了一个公共目录，不能去删别人的文件。

    两个必须做对的地方：

    * **全目录扫描而不是只看前 N 个**。``iterdir`` 顺序是文件系统的任意顺序，
      只看头部会让某一批文件永远轮不到被删（长会话里就是那些最老的）。
    * **按 mtime 排序后再删**。水位清理要求「从最旧的开始」，
      而目录顺序不代表年龄。
    """
    if out_dir is None:
        return 0
    cutoff = time.time() - ttl
    removed = 0
    try:
        entries = [f for f in out_dir.iterdir() if f.is_file() and f.name.startswith("win")]
    except (OSError, FileNotFoundError):
        return 0

    aged: list[tuple[float, Path]] = []
    for f in entries:
        try:
            aged.append((f.stat().st_mtime, f))
        except OSError:
            continue

    for mtime, f in aged:
        if removed >= SHOT_PRUNE_BATCH:
            return removed
        if mtime < cutoff:
            try:
                f.unlink()
                removed += 1
            except OSError:
                continue

    # TTL 没清够（会话密集且都在 10 分钟内）就按水位删最旧的。
    # 重新数一次是因为上面可能已经删掉一批。
    alive = sorted(
        ((m, f) for m, f in aged if _exists(f)), key=lambda x: x[0]
    )
    for _mtime, f in alive[: max(0, len(alive) - max_files)]:
        if removed >= SHOT_PRUNE_BATCH:
            break
        try:
            f.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


#: 截图尺寸上限的默认档位（像素）。0 = 不降采样，保持设备原始像素。
#:
#: 为什么不设默认值：降采样是**减法**，省带宽与 token 的同时会砍掉细节。
#: 实测 3360x2050 降到 1280 后小字仍然可读，但对密集表格/IDE 这类界面，
#: 分辨率就是定位精度。默认关闭，把选择权放在调用方，比悄悄改所有老行为安全。
DEFAULT_MAX_DIMENSION = 0

#: 上限档位的合法区间。低于下限的图连按钮都糊成一团，等于把失败伪装成成功。
MIN_MAX_DIMENSION = 64


def normalize_max_dimension(value: int | None) -> int:
    """校验尺寸上限。0/None = 关闭；其余必须是 ≥64 的整数。

    拒绝负数与 0 附近的小值，而不是「钳到最小值」：调用方传 32 时想要的是
    一张能看清控件的图，静默给 64 会让它以为参数生效了。
    """
    if value is None:
        return 0
    if isinstance(value, bool):  # bool 是 int 的子类，必须显式拦掉
        raise ComputerUseError(ErrorCode.UNRESOLVABLE, f"max_dimension 不是布尔值：{value!r}")
    try:
        limit = int(value)
    except (TypeError, ValueError) as e:
        raise ComputerUseError(
            ErrorCode.UNRESOLVABLE, f"max_dimension 必须是整数：{value!r}"
        ) from e
    if limit == 0:
        return 0
    if limit < MIN_MAX_DIMENSION:
        raise ComputerUseError(
            ErrorCode.UNRESOLVABLE,
            f"max_dimension={limit} 太小，图像会糊到无法定位",
            f"取 ≥{MIN_MAX_DIMENSION}；常用的档位是 1280 / 1600，0 表示不降采样",
        )
    return limit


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


#: 各平台的截图实现真正能产出的格式。
#: macOS 交给 screencapture 的 ``-t``，四种都行；Windows 用 GDI 取位图后自己编码，
#: 只实现了 PNG（jpeg/tiff 要引入编码器，BMP 无法作为 MCP Image 返回）。
WIN_FORMATS: frozenset[str] = frozenset({"png"})


def _platform_formats() -> frozenset[str]:
    return WIN_FORMATS if _is_win() else ALLOWED_FORMATS


def normalize_format(fmt: str | None) -> str:
    """校验并归一化截图格式。非法值直接报错，不做「尽量猜一个」。

    平台差异在这里就拦下，而不是等到 GDI 位图都取完才发现编不出来：
    早失败几毫秒，错误也落在离调用方更近的地方。
    """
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
    allowed = _platform_formats()
    if value not in allowed:
        raise ComputerUseError(
            ErrorCode.UNRESOLVABLE,
            f"当前平台不支持截图格式 {value}",
            f"改用 {sorted(allowed)[0]}；Windows 走 GDI 取位图后自行编码，未引入 jpeg/tiff 编码器",
        )
    return value


def region_bounds(window: Rect, region: list[int]) -> Rect:
    """窗口左上角为原点，越界直接拒绝，不能静默扩大截取范围。"""
    if not isinstance(region, list) or len(region) != 4 or any(type(v) is not int for v in region):
        raise ComputerUseError(ErrorCode.UNRESOLVABLE, "region 需要四个整数 [x,y,width,height]")
    x, y, width, height = region
    if (min(x, y) < 0 or min(width, height) <= 0
            or x + width > window.width or y + height > window.height):
        raise ComputerUseError(ErrorCode.OUT_OF_BOUNDS, "region 超出窗口或尺寸无效")
    return Rect(window.x + x, window.y + y, width, height)


def capture_window(
    window_id: int,
    out_dir: Path | None = None,
    fmt: str = "png",
    max_dimension: int | None = None,
    *, region: list[int] | None = None,
) -> Capture:
    """按窗口 ID 截图。

    使用 -l 参数只截该窗口，截图内容不含桌面其他部分，
    因此像素原点即窗口左上角，换算最直接。

    ``max_dimension`` 限制输出长边（像素）：给多模态模型看图时，原图动辄
    3000+ 宽，传输带宽与视觉 token 都按面积走。0/None = 不降采样（默认，
    输出与旧版逐字节相同）。
    """
    from ..permissions import require_screen_recording
    from .. import screens as screen_mod

    # 两个参数校验都必须在触碰磁盘/子进程之前：非法 fmt 交给 screencapture
    # 只让人看到「输出为空」，非法 max_dimension 则会先截一张大图再报错。
    fmt = normalize_format(fmt)
    limit = normalize_max_dimension(max_dimension)
    require_screen_recording()

    win = get_window(window_id)
    area = region_bounds(win.bounds, region) if region is not None else None
    # 几何校验必须在截图**之前**做：窗口只有一部分在屏内时，截出来的是屏内
    # 那部分，而 scale 仍按完整逻辑宽算，于是整张图的坐标被系统性放错比例。
    # 这里只标记不报错（截图本身对「读文字」仍可用），由需要坐标的调用方
    # 在把图交给模型前做 fail-closed 判定。
    geometry_ok, geometry_note, _disp = screen_mod.fit_rect(win.bounds)
    # 调用方可能传 str：不归一的话下面的 mkdir 会报「'str' has no attribute mkdir」。
    target_dir = Path(out_dir) if out_dir is not None else Path(tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX))
    target_dir.mkdir(parents=True, exist_ok=True)
    # 先清理旧图再截新的：长时间运行的会话里这一步防止磁盘被慢慢吃满。
    prune_shots(target_dir)
    out = target_dir / f"win{window_id}_{time.time_ns()}.{fmt}"

    # 窗口 ID 是 Win32 HWND，若它是输入桌面上的句柄，必须在那个桌面存活期间截图，
    # 否则 GetWindowDC 会失败。所以目标窗口的枚举也在这段里做完（win 已在上面取）。
    started = time.perf_counter()
    try:
        if area is None:
            native = _shoot(window_id, fmt, out, limit)
        elif _is_win():
            _shoot_win(window_id, fmt, out, crop=(win.bounds, area))
            native = None
        else:
            native = _shoot_mac_cg(window_id, fmt, out, limit, crop=(win.bounds, area))
            if not native:
                raise ComputerUseError(ErrorCode.INTERNAL, "局部截图失败，未改截整窗")
        if area is not None and get_window(window_id) != win:
            raise ComputerUseError(ErrorCode.STALE_ELEMENT, "截图期间窗口已变化，请重新定位")
        pw, ph = _image_size(out)
        if win.bounds.width <= 0 or win.bounds.height <= 0:
            raise ComputerUseError(ErrorCode.WINDOW_NOT_FOUND, f"窗口 {window_id} 尺寸异常")
    except ComputerUseError:
        # 没交出可用截图就不该把文件和自建目录留在磁盘上。
        # ``drop_shot`` 自带「这是不是我们的临时目录」判定，调用方给的
        # ``out_dir`` 不会被删。
        drop_shot(out)
        raise

    # scale 必须由**输出文件**的宽反推：降采样后它还乘了缩放系数，
    # 用设备倍率会让模型给的像素坐标系统性偏小。
    scale = pw / (area or win.bounds).width
    nw, nh = native or (pw, ph)

    return Capture(
        path=out,
        window=win,
        pixel_width=pw,
        pixel_height=ph,
        scale=scale,
        elapsed_ms=(time.perf_counter() - started) * 1000,
        native_width=nw,
        native_height=nh,
        max_dimension=limit,
        geometry_ok=geometry_ok,
        geometry_note=geometry_note,
        region=area,
    )


#: 截图实现的选择：``"win"`` / ``"mac"`` / ``None``（跟随平台）。
#: 与 ``coords._PLATFORM_OVERRIDE`` 同源：单测用替身替换外部命令时，
#: 必须能强制走某个平台的实现，否则用例在 Windows 上会被分派到 PrintWindow。
_PLATFORM_OVERRIDE: str | None = None

#: 关掉 macOS 的 CG 直取快路径，强制回到 ``screencapture`` 子进程。
#: 单测与排障用：两条路径的像素内容实测一致（缩略图逐像素差异 0.00%），
#: 但出问题时需要能证明「换回老路径是否就好了」。
_FORCE_CLI_CAPTURE = False

#: 扩展名 → 系统 UTI。CGImageDestination 要的是 UTI，不是扩展名。
_MAC_UTI = {
    "png": "public.png",
    "jpeg": "public.jpeg",
    "jpg": "public.jpeg",
    "tiff": "public.tiff",
}


def _is_win() -> bool:
    if _PLATFORM_OVERRIDE is not None:
        return _PLATFORM_OVERRIDE == "win"
    from .. import platform as plat

    return plat.WINDOWS


def _shoot(window_id: int, fmt: str, out: Path, max_dimension: int = 0) -> tuple[int, int] | None:
    """按平台截图并校验落盘结果；失败全部转成 ``ComputerUseError``。

    返回值是「降采样前的像素尺寸」，未知时为 ``None``（此时输出尺寸即原始尺寸）。
    只有 macOS 的 CG 路径知道自己拍到了多大一张图；GDI 与 screencapture 子进程
    都是先落盘、再读文件，没有额外的信息可报。
    """
    if _is_win():
        _shoot_win(window_id, fmt, out)
        return None
    return _shoot_mac(window_id, fmt, out, max_dimension)


def _shoot_mac(
    window_id: int, fmt: str, out: Path, max_dimension: int = 0
) -> tuple[int, int] | None:
    """按窗口截图：优先 CG 直取，失败再退回 ``screencapture`` 子进程。

    两条路径产出**逐像素相同**的图像（同窗口缩略图比对差异 0.00%），
    差别只在耗时。实测同一台机器、同一个 1680x1025 窗口：

    * ``screencapture -l``：中位 265ms（进程启动 + 编码 + 落盘）
    * CG 直取 + CGImageDestination：1x 49ms / 2x 147ms

    最后一行是这里选 2x 的理由：1x 靠 ``kCGWindowImageNominalResolution``
    拿低分辨率，快 3 倍但 Retina 细节丢一半，视觉模型定位精度会下降。
    保真优先，速度已经够用。

    尺寸上限只有 CG 路径能做（``screencapture`` 的 ``-R`` 裁区域但不能缩放）。
    回退到子进程时约束不成立，由 ``Capture.max_dimension_applied`` 如实报出。
    """
    if not _FORCE_CLI_CAPTURE:
        native = _shoot_mac_cg(window_id, fmt, out, max_dimension)
        if native:
            return native
    _shoot_mac_cli(window_id, fmt, out)
    return None


def _shoot_mac_cg(
    window_id: int, fmt: str, out: Path, max_dimension: int = 0,
    *, crop: tuple[Rect, Rect] | None = None,
) -> tuple[int, int] | None:
    """用公开 API 的 CGWindowListCreateImage 直取窗口位图并编码落盘。

    返回降采样前的像素尺寸；返回 ``None`` 表示「这条路这次不通」，
    调用方应退回子进程——**不抛异常**。不通的原因都可以正常回退，
    不该让调用方看见：

    * 窗口不在屏上（最小化 / 已关闭 / 在别的 Space）→ 返回 None
    * 老系统没有这个 API → ``ImportError`` / ``AttributeError``
    * 编码失败（磁盘满、UTI 不支持）→ ``CGImageDestinationFinalize`` 为 False

    注意 ``kCGWindowImageBoundsIgnoreFraming``：不加它会连窗口阴影一起拍，
    像素尺寸比 ``screencapture -l`` 大一圈，``scale = 像素宽 / 逻辑宽`` 会算错。

    缩放用 ``kCGImageDestinationImageMaxPixelSize`` 而不是自己画一遍：实测
    3360x2050 → 1280 时，手动重绘 156ms，带这个属性 120ms，体积 384KB → 271KB。
    CGImage 是惰性的（抓图本身 4ms），真正的开销在 ``AddImage`` 触发的光栅化
    与编码；只有这个属性能同时减掉两端，重绘反而多付一次绘制。
    """
    try:
        import Quartz
        from Foundation import NSURL
    except ImportError:
        return None

    uti = _MAC_UTI.get(fmt)
    if uti is None:
        return None

    try:
        img = Quartz.CGWindowListCreateImage(
            Quartz.CGRectNull,
            Quartz.kCGWindowListOptionIncludingWindow,
            window_id,
            Quartz.kCGWindowImageBoundsIgnoreFraming,
        )
    except Exception:
        return None
    if img is None:
        return None
    if _is_blank(img):
        # 拿到一张纯色图：多半是权限/受保护窗口。别拿它当成功，
        # 退回子进程让真正的错误（或真正的内容）浮上来。
        return None

    if crop is not None:
        window, area = crop
        try:
            scale = Quartz.CGImageGetWidth(img) / window.width
            if abs(Quartz.CGImageGetHeight(img) - scale * window.height) > 1:
                return None
            rect = Quartz.CGRectMake(
                (area.x - window.x) * scale, (area.y - window.y) * scale,
                area.width * scale, area.height * scale,
            )
            img = Quartz.CGImageCreateWithImageInRect(img, rect)
            if img is None:
                return None
        except Exception:
            return None

    native: tuple[int, int] | None = None
    try:
        native = (int(Quartz.CGImageGetWidth(img)), int(Quartz.CGImageGetHeight(img)))
    except Exception:
        native = None

    props = None
    if max_dimension and native and max(native) > max_dimension:
        props = {Quartz.kCGImageDestinationImageMaxPixelSize: int(max_dimension)}
    elif max_dimension and native is None:
        # 拿不到原始尺寸时仍然交给 ImageIO 自己约束：它按长边缩小，
        # 比放弃参数、悄悄输出一张巨图更接近调用方的意图。
        props = {Quartz.kCGImageDestinationImageMaxPixelSize: int(max_dimension)}

    try:
        dest = Quartz.CGImageDestinationCreateWithURL(
            NSURL.fileURLWithPath_(str(out)), uti, 1, None
        )
        if dest is None:
            return None
        Quartz.CGImageDestinationAddImage(dest, img, props)
        if not Quartz.CGImageDestinationFinalize(dest):
            return None
    except Exception:
        return None
    finally:
        # CGImage 是惰性的，不显式释放时它会一直持有底层 IOSurface；
        # 长会话里每张图都留一份就是几 GB。
        del img

    # 与子进程路径同一条验收标准：文件真的落了、且不是空壳。
    try:
        if out.stat().st_size < (33 if crop is not None else 100):
            return None
    except OSError:
        return None
    return native


def _is_blank(img) -> bool:
    """图像是否整张同一颜色（即「没有真的拍到内容」）。

    为什么不能只看文件大小：纯黑 3360x2050 的 PNG 有 122KB，体积检查形同虚设。
    macOS 15 起，对未授权或受保护窗口，``CGWindowListCreateImage`` 会返回
    **尺寸正确但内容空白**的图而不是 nil —— 不拦就会把黑屏交给模型，
    而回退逻辑永远不触发（这是 fail-open，比慢危险得多）。

    实测：抽样取 4096 个像素只要 0.08ms，相对编码的 ~150ms 可以忽略。
    真实窗口在前几个采样点就能出现多种颜色，因此遇到第 2 种颜色立即返回。

    代价：整张纯色的窗口（例如刚开的全白文档）会被判为空白并退回子进程，
    只是多花一次另启进程的时间，结论不变。
    """
    try:
        import Quartz

        data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(img))
    except Exception:
        return False  # 拿不到像素就不做结论，宁可当它有事
    n = len(data)
    if n < 4:
        return True
    base = bytes(data[0:3])
    step = max(4, (n // 4096) // 4 * 4) or 4
    for i in range(step, n - 3, step):
        if bytes(data[i : i + 3]) != base:
            return False
    return True


def _shoot_mac_cli(window_id: int, fmt: str, out: Path) -> None:
    """调 ``screencapture``。快路径不通时的兜底，也是权限报错的唯一来源。"""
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


def _pixel_bgra_to_png(width: int, height: int, bgra: bytes, out: Path) -> None:
    """BGRA 像素（PrintWindow 的原生布局）→ PNG 文件。

    不引入 Pillow：PNG 的非压缩部分只比「每行加一个 filter 字节」多一个头和一个
    CRC 块，用 zlib 就能写出几乎所有查看器都认的图。
    用 filter 类型 2（Up）：相邻行差值通常比原始值熵低，竖直渐变/纯色区域的
    压缩率明显好于 filter 0，成本只是多一次减法。
    """
    stride = width * 4
    rows = bytearray()
    prev = bytes(stride)
    for y in range(height):
        line = bgra[y * stride : (y + 1) * stride]
        rows.append(2)  # filter: Up
        rows.extend((line[i] - prev[i]) & 0xFF for i in range(stride))
        prev = line

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)  # 8bit RGBA
    out.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(bytes(rows), 6))
        + _chunk(b"IEND", b"")
    )


def _shoot_win(window_id: int, fmt: str, out: Path, *, crop: tuple[Rect, Rect] | None = None) -> None:
    """Windows 窗口截图：``PrintWindow(PW_RENDERFULLCONTENT)`` → GDI 位图 → PNG。

    为何不用全屏截图后裁切：全屏截图会把窗口上方遮挡的其它窗口一起拍进来，
    而视觉模型看到的内容和实际点击的对象必须是同一个。

    ``PW_RENDERFULLCONTENT`` 是 Win8.1+ 的旗标，让 DWM 把 DirectComposition
    渲染的内容（Chrome/Edge、Electron 应用）也画进我们的 DC；缺了它，
    现代应用的截图会是全黑或只剩标题栏。
    """
    import ctypes
    from ctypes import wintypes

    from ..windows import _ensure_dpi_aware, _window_rect

    _ensure_dpi_aware()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    gdi32 = ctypes.windll.gdi32  # type: ignore[attr-defined]
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]

    bounds = _window_rect(window_id)
    if bounds is None:
        raise ComputerUseError(
            ErrorCode.WINDOW_NOT_FOUND, f"窗口 {window_id} 已不存在", "调用 list_windows 重新枚举"
        )
    width, height = int(bounds.width), int(bounds.height)
    # 屏幕 DC 必须先声明为 MM_TEXT 不必要，但必须用 GetDC(0) 作为参照：
    # 用窗口自身 DC 作为参照会在某些主题下得到 1bpp 位图。
    screen_dc = user32.GetDC(0)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    old = gdi32.SelectObject(mem_dc, bitmap)

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    try:
        # PW_RENDERFULLCONTENT = 2
        if not user32.PrintWindow(wintypes.HWND(window_id), mem_dc, 2):
            raise ComputerUseError(
                ErrorCode.INTERNAL,
                f"PrintWindow 失败（窗口 {window_id}）",
                "窗口可能已最小化或被系统保护；先调用 activate 让窗口可见再重试",
            )
        info = _BITMAPINFOHEADER()
        info.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        info.biWidth = width
        info.biHeight = -height  # 负高 = 自上而下，省一次翻转
        info.biPlanes = 1
        info.biBitCount = 32
        info.biCompression = 0  # BI_RGB
        buf = ctypes.create_string_buffer(width * height * 4)
        gdi32.GetDIBits.argtypes = [
            wintypes.HDC,
            wintypes.HBITMAP,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int
        lines = gdi32.GetDIBits(
            mem_dc, bitmap, 0, height, buf, ctypes.byref(info), 0
        )
        if lines == 0:
            raise ComputerUseError(ErrorCode.INTERNAL, "读取截图像素失败", "重试或改用 fmt=png")
    finally:
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(0, screen_dc)

    data = buf.raw
    if fmt != "png":
        # 正常情况下 normalize_format 已经在入口拦掉；留这一层是为了防止
        # 有人绕过它直接调 _shoot_win，而不是把位图当成 PNG 写出去。
        raise ComputerUseError(
            ErrorCode.UNRESOLVABLE,
            f"Windows 截图不支持 {fmt}，仅支持 png",
            "改用 fmt=png",
        )
    if crop is not None:
        window, area = crop
        if bounds != window:
            raise ComputerUseError(ErrorCode.STALE_ELEMENT, "截图前窗口已移动")
        left, top = int(area.x - window.x), int(area.y - window.y)
        stride = width * 4
        width, height = int(area.width), int(area.height)
        data = b"".join(data[start:start + width * 4] for start in
                        range(top * stride + left * 4, (top + height) * stride + left * 4, stride))
    _pixel_bgra_to_png(width, height, data, out)

    # 小块纯色区域生成的有效 PNG 也可能小于 100 字节，之后仍会读图头核对尺寸。
    if not out.exists() or out.stat().st_size < (33 if crop is not None else 100):
        raise ComputerUseError(
            ErrorCode.INTERNAL, "截图输出为空", "窗口可能位于另一张桌面或被系统保护"
        )


#: 宽向像素数与「高向 scale × 逻辑宽」允许的偏差（像素）。
#: 这个检查专门拓「加法偏差」：截图包了阴影/边缘时宽度会多出一截，
#: 而多出的像素数**不随窗口宽增长**——523pt 的窗口多 60px 是 5.4%，
#: 但 1600pt 的窗口多 60px 只有 1.8%，纯相对阈值就放过它了。
_SCALE_PIXEL_SLACK = 2.0
#: 除固定允差外再按图宽留 0.05%：非整数缩放档位下乘积有舍入误差，
#: 3360px 宽允许 1.7px。两者取大，保证「60px 补边在任何宽度都拦得住」。
_SCALE_PIXEL_SLACK_FRACTION = 0.0005


def verify_scale(cap: Capture, tolerance: float = 0.05) -> tuple[bool, str]:
    """自检：宽高缩放比是否自洽，宽向像素数是否与逻辑宽匹配。

    两道判定，拓的是两类不同的失真：

    * **比例不一致**：窗口在截图期间改了尺寸，或存在非整数缩放（外接屏缩放档位），
      换算会累积误差。判据是相对偏差，阈值 5%。
    * **加法偏差**：截图比窗口多/少了一截像素（``screencapture -l`` 在窗口刚被
      程序化改过尺寸、阴影状态还没重排完时会包进左侧边缘）。这类偏差**不随窗口
      宽度增长**：实测文本编辑窗口 523pt 多 60px 是 5.4%（相对阈值能拦），
      而 1680pt 的窗口多 60px 只有 1.8%（相对阈值放行）。于是图上的
      ``scale = 像素宽 / 逻辑宽`` 比真实倍率大一点，每个像素对应的逻辑距离都被
      系统性缩小，原点也跟着偏。所以另加一道**按像素判定**的上限。

    与 ``geometry_ok`` 分工：这里只判比例是否自洽，那里判窗口是否完整落屏。
    两者都会让 scale 失真，任一失败都不能拿这张图换算。
    """
    bounds = getattr(cap, "region", None) or cap.window.bounds
    if bounds.height <= 0 or bounds.width <= 0:
        return False, "窗口尺寸异常"
    s_w = cap.scale
    s_h = cap.pixel_height / bounds.height

    # 两条判据分开算、一次报全。
    #
    # 为什么两条都要：相对阈值（5%）拦的是「比例不一致」，能抓住截图期间窗口被改了
    # 尺寸这类**乘法**失真；但它对「多出一截固定像素」太松——同一个 60px 补边，
    # 523pt 的窗口上是 5.4%（拦得住），1680pt 的窗口上只有 1.8%（放行）。
    # 后者就是真机那次 ``screencapture -l`` 把窗口边缘一起拍进来的情形，
    # 结果 ``scale`` 偏大、每个像素对应的逻辑距离被系统性缩小。所以补一条
    # **按像素**的判据，用高向 scale（没被横向补边污染）反推宽度应当多少像素。
    expected_w = bounds.width * s_h
    slack = max(_SCALE_PIXEL_SLACK, expected_w * _SCALE_PIXEL_SLACK_FRACTION)
    drift = cap.pixel_width - expected_w
    drift_bad = abs(drift) > slack
    aspect_bad = abs(s_w - s_h) / max(s_w, 1e-9) > tolerance
    if drift_bad or aspect_bad:
        parts = []
        if drift_bad:
            parts.append(
                f"截图宽度 {cap.pixel_width}px 与图像范围逻辑宽 "
                f"{bounds.width:.0f}pt × 倍率 {s_h:.3f} 相差 {drift:+.1f}px"
                f"（允许 ±{slack:.1f}）"
            )
        if aspect_bad:
            parts.append(f"宽向 scale={s_w:.3f} 与高向 scale={s_h:.3f} 不一致")
        return False, "；".join(parts) + "，截图包进了窗口阴影/边缘，或截图期间尺寸变了"

    if abs(s_w - 1.0) > 1e-3 and abs(s_w - 2.0) > 1e-3:
        return True, f"非整数缩放 {s_w:.3f}，请留意坐标精度"
    return True, f"scale={s_w:.3f}"


def coordinate_problem(cap: Capture) -> str | None:
    """这张图能否用来换算坐标：能用返回 ``None``，不能用返回原因。

    两个条件都必须过：

    * ``geometry_ok`` —— 窗口完整落在一块显示器上。只有一半在屏上时，
      ``screencapture -l`` 交出的只是屏内那部分，而 ``scale`` 仍按完整逻辑宽算，
      于是图上每个像素对应的逻辑距离都错了，偏移量随离屏距离线性增长。
    * ``verify_scale`` —— 宽向与高向比例自洽（截图期间窗口没改尺寸）。

    「附一个 ``ok=false`` 字段仍然返图」在这件事上不成立：模型看不到图是裁过的，
    它只会照着给坐标，字段被忽略是常态。所以判定必须由服务端做成硬约束。
    """
    if not cap.geometry_ok:
        return cap.geometry_note or "窗口未完整落在显示器内"
    ok, note = verify_scale(cap)
    if not ok:
        return note
    return None


def project_bounds(cap: Capture, pixel_rect: tuple[float, float, float, float]) -> Rect:
    """视觉模型给出的窗口内像素框 → 全局逻辑坐标框。"""
    px, py, pw, ph = pixel_rect
    p1 = cap.pixel_to_logical(px, py)
    p2 = cap.pixel_to_logical(px + pw, py + ph)
    return Rect(x=p1.x, y=p1.y, width=p2.x - p1.x, height=p2.y - p1.y)
