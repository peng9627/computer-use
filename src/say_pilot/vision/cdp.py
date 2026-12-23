"""CDP 浏览器通道：把网页内容从 ``AXWebArea`` 里挖出来。

为什么必须单独走 CDP：Chrome/Safari 在 AX 树里只暴露一个 ``AXWebArea``，
内部的按钮、输入框、链接全在里面，AX 侧拿不到（或者拿到的是一堆无意义
的 ``AXGroup``）。CDP 的 ``Accessibility.getFullAXTree`` 给的是与 AX 同构的
语义树，DOM 侧的 ``DOM.getBoxModel`` 能给像素级位置。

连接方式（两种都支持，按顺序探测）：

1. 显式指定 ``port``；
2. 从 ``http://127.0.0.1:<port>/json/version`` 探测（默认扫 9222 与
   9223~9230 一小段）。**只有浏览器以 ``--remote-debugging-port`` 启动才有**，
   所以拿不到就如实返回 ``available=False``，不要静默降级。

这里刻意不引入 websocket 依赖：CDP 的 HTTP 端点（``/json/list``）足够
发现 target，真正的命令通道是 WebSocket，用标准库之外的 ``websockets``
代价太大。因此本模块用最小的 WS 客户端（仅文本帧、无扩展、无压缩）——
CDP 只需要这些。若后续发现浏览器要求 permessage-deflate，再补。
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterable

from ..types import SayPilotError, ErrorCode, Rect, Role, TreeNode
from ..voice import barge_in

#: 浏览器常见调试端口。9222 是 Chrome 的默认值，其余为多实例常见取值。
DEFAULT_PORTS = (9222, 9223, 9224, 9225)

#: CDP 的 ``Accessibility.getFullAXTree`` 角色 → 本服务角色。
#: 只映射「可操作/有语义」的部分，其余一律 UNKNOWN，交给透明容器提升逻辑。
_CDP_ROLE_MAP: dict[str, Role] = {
    "button": Role.BUTTON,
    "checkbox": Role.CHECKBOX,
    "radio": Role.RADIO,
    "radiogroup": Role.UNKNOWN,
    "textbox": Role.TEXT_FIELD,
    "searchbox": Role.TEXT_FIELD,
    "combobox": Role.DROP_DOWN,
    "listbox": Role.DROP_DOWN,
    "link": Role.LINK,
    "tab": Role.TAB,
    "tablist": Role.UNKNOWN,
    "menuitem": Role.MENU_ITEM,
    "menu": Role.UNKNOWN,
    "row": Role.ROW,
    "cell": Role.CELL,
    "gridcell": Role.CELL,
    "columnheader": Role.CELL,
    "rowheader": Role.CELL,
    "table": Role.TABLE,
    "grid": Role.TABLE,
    "image": Role.ICON,
    "img": Role.ICON,
    "StaticText": Role.TEXT,
    "text": Role.TEXT,
    "heading": Role.TEXT,
    "RootWebArea": Role.WEB_AREA,
    "WebArea": Role.WEB_AREA,
    "generic": Role.UNKNOWN,
    "group": Role.UNKNOWN,
    "list": Role.UNKNOWN,
    "listitem": Role.ROW,
    "paragraph": Role.UNKNOWN,
    "none": Role.UNKNOWN,
    "presentation": Role.UNKNOWN,
    "section": Role.UNKNOWN,
    "article": Role.UNKNOWN,
    "navigation": Role.UNKNOWN,
    "main": Role.UNKNOWN,
    "banner": Role.UNKNOWN,
    "contentinfo": Role.UNKNOWN,
    "form": Role.UNKNOWN,
    "search": Role.UNKNOWN,
    "region": Role.UNKNOWN,
    "slider": Role.SLIDER,
    "scrollbar": Role.UNKNOWN,
    "dialog": Role.WINDOW,
    "alertdialog": Role.WINDOW,
}

#: 采集时直接跳过的角色（无信息量、且通常巨多）。
_SKIP_ROLES = {"StaticText"}  # 由 _label 折叠进父节点，单独展开会淹没界面

#: CDP 通道下「点击有语义」的角色 → 可报 ``press``。
#: 为什么只能按角色推断：Chrome 的 AX 树里根本没有 ``clickable`` 属性（只有
#: ``focusable`` / ``disabled`` / ``editable`` / ``readonly`` 这类），所以
#: 这里没有 AX 的 ``AXUIElementCopyActionNames``、也没有 UIA 的 Pattern 可探。
#: 好处是少了上百次探测请求；代价是这一路是按角色推断而非实测，文档必须写清。
_CDP_PRESSABLE_ROLES: frozenset[Role] = frozenset(
    {
        Role.BUTTON,
        Role.CHECKBOX,
        Role.RADIO,
        Role.MENU_ITEM,
        Role.LINK,
        Role.TAB,
        Role.ROW,
    }
)

#: 能接受 ``type_text`` 的角色。刻意不含 ``DROP_DOWN``：
#: ``type_backend`` 是「直接设 value + 派发 input/change」，对原生 ``<select>``
#: 只会改到一个不可见的 value，对自绘 combobox 则可能完全不生效——
#: 报出去就是承诺了一个做不到的动作。
_CDP_EDITABLE_ROLES: frozenset[Role] = frozenset({Role.TEXT_FIELD, Role.TEXT_AREA})

#: 能接受 ``focus`` 的角色。``focus_backend`` 调的是 DOM 的 ``focus()``，
#: 只有可聚焦元素才有效。可聚焦角色是上面两类的并集。
_CDP_FOCUSABLE_ROLES: frozenset[Role] = _CDP_PRESSABLE_ROLES | _CDP_EDITABLE_ROLES

#: 单个 target 的节点上限，防止 SPA 页面把内存打爆。
MAX_CDP_NODES = 3000


# ---------------------------------------------------------------------------
# 发现
# ---------------------------------------------------------------------------


#: 回环地址候选。
#:
#: 实测 Chrome 的 DevTools 端点**只监听 IPv6 回环**（日志显示
#: ``DevTools listening on ws://[::1]:9222/...``），而 bind 到 127.0.0.1
#: 会报 Address already in use。所以两个地址都要试。
_LOOPBACKS = ("127.0.0.1", "[::1]")


def _http_json(url: str, timeout: float = 1.5) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 - 本机回环
        return json.loads(r.read().decode("utf-8"))


def _port_open(host: str, port: int, timeout: float = 0.15) -> bool:
    """TCP 预检：这个回环地址上真的有人在 LISTEN 吗。

    为什么需要它：本机对未监听端口不是回 RST 而是**丢 SYN**，于是每次
    ``urlopen`` 都要耗满超时。实测 4 个端口 × 2 个回环 × 1.5s ≈ 12s，
    而浏览器没开调试端口是常态——每次 ``get_ui_tree`` 白等 12 秒。
    TCP 预检同样要等超时，但只有 0.15s，且下面用线程并发发起，
    最坏 60ms 量级。

    ``_LOOPBACKS`` 里的 IPv6 字面量带方括号（那是给 URL 用的），
    ``create_connection`` 需要裸地址，所以先剥掉。
    """
    bare = host.strip("[]")
    try:
        with socket.create_connection((bare, port), timeout=timeout):
            return True
    except OSError:
        return False


def open_ports(ports: Iterable[int] = DEFAULT_PORTS, *, timeout: float = 0.15) -> list[int]:
    """并发预检，按输入顺序返回真的在 LISTEN 的端口。

    并发是必要的：串行预检虽然比 HTTP 快 28 倍，但 8 次 × 150ms 仍是 1.2s，
    而 ``get_ui_tree`` 的降级路径要的可接受预算是百毫秒级。
    """
    wanted = list(ports)
    probes = [(p, h) for p in wanted for h in _LOOPBACKS]
    if not probes:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(probes))) as pool:
        flags = list(pool.map(lambda it: _port_open(it[1], it[0], timeout), probes))
    live = {p for (p, _), ok in zip(probes, flags) if ok}
    return [p for p in wanted if p in live]


def list_targets(port: int, timeout: float = 1.5) -> list[dict[str, Any]]:
    """列出该端口上的页面 target。失败抛 ``UNRESOLVABLE`` 而不是静默空列表。"""
    last: Exception | None = None
    for host in _LOOPBACKS:
        try:
            data = _http_json(f"http://{host}:{port}/json/list", timeout)
        except Exception as e:  # 连接拒绝 / 超时 / 非 JSON
            last = e
            continue
        return [t for t in data if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    raise SayPilotError(
        ErrorCode.UNRESOLVABLE,
        f"端口 {port} 上没有可用的 CDP 端点：{last}",
        "浏览器需以 --remote-debugging-port=9222 启动；未开启时请走 AX 或视觉通道",
    )


def version_info(port: int, timeout: float = 1.5) -> dict[str, Any]:
    """取 ``/json/version``。浏览器级的命令只能从这个端点声明的 ws 发出。"""
    last: Exception | None = None
    for host in _LOOPBACKS:
        try:
            return _http_json(f"http://{host}:{port}/json/version", timeout)
        except Exception as e:
            last = e
            continue
    raise SayPilotError(
        ErrorCode.UNRESOLVABLE, f"端口 {port} 上没有可用的 DevTools 端点：{last}"
    )


def discover(ports: Iterable[int] = DEFAULT_PORTS) -> list[dict[str, Any]]:
    """扫描候选端口，返回所有页面 target（附 ``port`` 字段）。全都没有时返回空列表。

    先做 TCP 预检再发 HTTP：浏览器没开调试端口时，逐个端口盲发 HTTP 请求
    会让每次取树白等十几秒（见 :func:`_port_open`）。
    """
    out: list[dict[str, Any]] = []
    for p in open_ports(ports):
        try:
            for t in list_targets(p):
                out.append({**t, "port": p})
        except SayPilotError:
            continue
    return out


# ---------------------------------------------------------------------------
# 归属判定：这个端口 / 这个 target 到底是哪个窗口的
# ---------------------------------------------------------------------------


#: 端口归属与窗口边界的额外请求超时。都走回环，正常在毫秒级。
PROBE_TIMEOUT = 2.0

#: 判定「CDP 报的窗口边界」与「本服务枚举到的窗口边界」是否为同一个窗口时
#: 允许的偏差。
#: 注意不能直接用宽高比绝对值比：CDP 的 bounds 是 DIP（设备无关像素），
#: ``windows.py`` 用的是 DWM 扩展边框的物理像素，150% 缩放下两者差 1.5 倍。
#: 只能比「形状」与「比例是否一致」，再按比例把位置换算到同一坐标系。
_ASPECT_TOLERANCE = 0.12
_SCALE_DRIFT = 0.15

#: 位置偏差容忍度（按窗口长边取比例）。实测同一窗口的偏差在 10px 内。
_POSITION_TOLERANCE = 0.15

#: 物理像素 / DIP 的合理区间：1.0（100%）到 3.0（300%），留一点余量。
_PLAUSIBLE_SCALE = (0.5, 4.0)


def port_owner_pid(port: int, timeout: float = PROBE_TIMEOUT) -> int | None:
    """这个调试端口属于哪个进程。拿不到返回 ``None``（不是 0，别和 pid 混）。

    为什么必须问这一句：``--remote-debugging-port`` 是**浏览器实例级**的开关，
    而本服务是按窗口取树的。同一个端口能被任何进程的页面响应，光凭「端口通了」
    就把别人窗口的 DOM 盖到本窗口的身份上——这正是跨窗口串树的根因。
    ``SystemInfo.getProcessInfo`` 只在 browser target 上可用（page target 会报
    ``only supported on the browser target``），所以必须连 ``/json/version``
    声明的那个 ws，而不是某个页面的 ws。
    """
    ws = version_info(port, timeout).get("webSocketDebuggerUrl")
    if not ws:
        return None
    sess = Session(ws, timeout=timeout)
    try:
        info = sess.call("SystemInfo.getProcessInfo")
    finally:
        sess.close()
    for p in info.get("processInfo") or []:
        if p.get("type") == "browser" and p.get("id") is not None:
            return int(p["id"])
    return None


def _bounds_of(value: Any) -> Rect | None:
    """把 CDP 的 ``bounds`` 字典转成 Rect；缺字段或全零时返回 None。"""
    if not isinstance(value, dict):
        return None
    try:
        rect = Rect(
            float(value.get("left", 0)),
            float(value.get("top", 0)),
            float(value.get("width", 0)),
            float(value.get("height", 0)),
        )
    except (TypeError, ValueError):
        return None
    return rect if rect.width > 0 and rect.height > 0 else None


def _scale_between(cdp_bounds: Rect, ref: Rect) -> float | None:
    """两个矩形之间的等比缩放系数（物理像素 / DIP）。形状或比例不一致就返回 None。

    DIP 与物理像素之间一定是**等比**变换：宽高两个方向算出的系数必须相同。
    差了就说明这根本不是一个窗口（或者窗口被非等比拉伸，那也不该认领）。
    """
    if min(cdp_bounds.width, cdp_bounds.height, ref.width, ref.height) <= 0:
        return None
    if abs((cdp_bounds.width / cdp_bounds.height) / (ref.width / ref.height) - 1) > _ASPECT_TOLERANCE:
        return None
    kx, ky = ref.width / cdp_bounds.width, ref.height / cdp_bounds.height
    if abs(kx / ky - 1) > _SCALE_DRIFT:
        return None
    scale = (kx + ky) / 2
    low, high = _PLAUSIBLE_SCALE
    return scale if low <= scale <= high else None


def _same_window(cdp_bounds: Rect, ref: Rect) -> bool:
    """CDP 报的窗口矩形与枚举到的窗口矩形是不是同一个窗口（含位置校验）。"""
    scale = _scale_between(cdp_bounds, ref)
    if scale is None:
        return False
    dx = abs(cdp_bounds.x * scale - ref.x)
    dy = abs(cdp_bounds.y * scale - ref.y)
    return dx + dy <= _POSITION_TOLERANCE * max(ref.width, ref.height)


def _claim_target(
    port: int, ref: Rect, title: str, timeout: float = PROBE_TIMEOUT, *, owner_verified: bool
) -> tuple[dict[str, Any] | None, str]:
    """在端口上找出属于 ``ref`` 这个窗口的页面 target。

    返回 ``(target, 失败原因)``。同一浏览器窗口开了多个标签时返回**第一个**
    命中的页面——归属已由窗口边界证明，标签选择仍沿用既有行为，但 ``act``
    会绑定到这个具体的 ``target_id``，不会漂到别的窗口去。

    ``owner_verified`` 是 ``port_owner_pid`` 已确认“这个端点属于本 pid”。
    只有在这种情形下，「端口上只有一个页面」才能当成归属证明：浏览器每个
    窗口至少有一个标签页，端点又是自己的，那唯一一页只可能属于这个窗口。
    归属读不到时必须走边界比对——不能把「未证伪」当成「已证实」。
    """
    targets = list_targets(port, timeout)
    if not targets:
        return None, "端口上没有页面 target"
    if len(targets) == 1:
        if owner_verified:
            return targets[0], ""
        return None, "端口归属未确认，唯一页面也不能当成本窗口的"

    ws = version_info(port, timeout).get("webSocketDebuggerUrl")
    if not ws:
        return None, "拿不到 browser 端点，无法判断页面属于哪个窗口"
    boxes: list[tuple[dict[str, Any], Rect | None]] = []
    sess = Session(ws, timeout=timeout)
    try:
        for t in targets:
            try:
                info = sess.call("Browser.getWindowForTarget", {"targetId": t["id"]})
            except SayPilotError:
                boxes.append((t, None))
                continue
            boxes.append((t, _bounds_of(info.get("bounds"))))
    finally:
        sess.close()

    # 第一关：形状与缩放都对得上（排除别的窗口、别的显示器缩放）
    plausible = [(t, b) for t, b in boxes if b is not None and _scale_between(b, ref) is not None]
    if not plausible:
        # 最小化的窗口边界会归零，CDP 那边也就没有可用矩形；此时只认标题
        return _pick_by_title(targets, title)
    if len(plausible) == 1:
        return plausible[0][0], ""

    # 第二关：位置。两个等大窗口必须靠这个分开
    near = [(t, b) for t, b in plausible if b is not None and _same_window(b, ref)]
    if len(near) == 1:
        return near[0][0], ""
    if not near:
        return None, "同尺寸页面都不在该窗口的位置上"
    # 第三关：标题。两个窗口位置重叠（如级联叠放）时只能靠它
    return _pick_by_title([t for t, _ in near], title)


def _pick_by_title(
    targets: list[dict[str, Any]], title: str
) -> tuple[dict[str, Any] | None, str]:
    """按「页面标题是窗口标题的子串」唯一确定一个 target。

    窗口标题形如 ``Example Domain - Google Chrome``，页面标题则是
    ``Example Domain``，所以只能做子串匹配。匹配不唯一就不猜：认领错的代价
    是把别人窗口的 DOM 当成这棵树的答案。
    """
    if not title:
        return None, "窗口无标题、边界也对不上，无法确认页面归属"
    hits = [t for t in targets if t.get("title") and str(t["title"]) in title]
    if len(hits) == 1:
        return hits[0], ""
    if not hits:
        return None, f"没有页面的标题出现在窗口标题 {title!r} 里"
    return None, f"{len(hits)} 个页面都可能是该窗口，无法确定归属"


def claim(
    ports: Iterable[int], *, pid: int, bounds: Rect, title: str = "",
    timeout: float = PROBE_TIMEOUT,
) -> tuple[int | None, dict[str, Any] | None, str]:
    """在候选端口里认领属于 ``(pid, bounds)`` 那个窗口的页面。

    返回 ``(port, target, 失败原因)``。**认领不到就返回 None，绝不猜**：
    猜错的代价是把别人窗口的 DOM 盖上本窗口的身份证——调用方按这棵树点击，
    动作会落到一个它从未看到过的页面上，而且全程不报错。
    """
    notes: list[str] = []
    for port in ports:
        try:
            owner = port_owner_pid(port, timeout)
        except Exception as e:  # noqa: BLE001 - 端点可能中途消失
            owner = None
            notes.append(f"{port}: 端口归属不可读（{type(e).__name__}）")
        if owner is not None and owner != pid:
            notes.append(f"{port}: 属于进程 {owner}，不是本窗口的")
            continue
        try:
            target, why = _claim_target(
                port, bounds, title, timeout, owner_verified=owner is not None
            )
        except SayPilotError as e:
            notes.append(f"{port}: {e.message}")
            continue
        if target is not None:
            return port, target, ""
        notes.append(f"{port}: {why}")
    return None, None, "；".join(notes) or "没有可认领的调试端口"


# ---------------------------------------------------------------------------
# 最小 WebSocket 客户端（仅文本帧）
# ---------------------------------------------------------------------------


class _WS:
    """够用就好的 WS 客户端：RFC 6455 文本帧，无扩展、无分片重组。

    CDP 的消息都是单个文本帧，且服务端不要求 permessage-deflate，
    所以没必要为此引入依赖。
    """

    def __init__(self, url: str, timeout: float = 5.0) -> None:
        from urllib.parse import urlparse

        u = urlparse(url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        path = u.path + (f"?{u.query}" if u.query else "")
        self._sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        # Host 头必须与 endpoint 声明的名字完全一致（含 IPv6 方括号），
        # 否则 Chrome 会以 500 拒绝——这是它对 DNS rebinding 的防护。
        host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode())
        # 读到头部结束为止；握手成功后同一 socket 继续用于帧传输
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise SayPilotError(ErrorCode.INTERNAL, "CDP WebSocket 握手被中断")
            buf += chunk
        head, self._pending = buf.split(b"\r\n\r\n", 1)
        if b"101" not in head.split(b"\r\n")[0]:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE,
                f"CDP WebSocket 握手失败：{head.split(b'\r\n')[0].decode(errors='replace')}",
                "Chrome 会校验 Host 头；若用了 IPv6 端点，地址必须带方括号",
            )

    # -- 帧 --------------------------------------------------------------

    def send(self, text: str) -> None:
        data = text.encode()
        header = bytearray([0x81])  # FIN + text
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 1 << 16:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self._sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n: int) -> bytes:
        buf = self._pending
        self._pending = b""
        while len(buf) < n:
            chunk = self._sock.recv(max(4096, n - len(buf)))
            if not chunk:
                raise SayPilotError(ErrorCode.INTERNAL, "CDP 连接被关闭")
            buf += chunk
        out, self._pending = buf[:n], buf[n:]
        return out

    def recv(self) -> str:
        while True:
            b0, b1 = self._recv_exact(2)
            opcode = b0 & 0x0F
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            masked = b1 & 0x80
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:  # close
                raise SayPilotError(ErrorCode.INTERNAL, "CDP 连接被对端关闭")
            if opcode in (0x9, 0xA):  # ping/pong 直接忽略
                continue
            return payload.decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


class Session:
    """一个页面 target 的 CDP 会话。"""

    def __init__(self, ws_url: str, timeout: float = 8.0) -> None:
        self._ws = _WS(ws_url, timeout=timeout)
        self._seq = 0

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if method == "Runtime.callFunctionOn":
            barge_in.check()
        self._seq += 1
        mid = self._seq
        self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        # 事件帧（无 id）会被跳过；CDP 可能在此之前推一堆事件
        while True:
            msg = json.loads(self._ws.recv())
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise SayPilotError(
                    ErrorCode.INTERNAL, f"CDP {method} 失败：{msg['error']}"
                )
            result = msg.get("result", {})
            # ``exceptionDetails`` 是「协议调用成功、但被调 JS 抛了异常」。
            # 只判 ``error`` 会把它读成 `result.value` 为 None 的成功：
            # 真机实测在文本节点上滚屏抛 ``el.scrollIntoView is not a function``，
            # 上层拿到 None 后报 ok=true，滚动一动不动却显示成功。
            exc = result.get("exceptionDetails")
            if exc:
                detail = ((exc.get("exception") or {}).get("description")
                          or exc.get("text") or "")
                raise SayPilotError(
                    ErrorCode.INTERNAL,
                    f"CDP {method} 里的脚本抛异常：{detail.strip().splitlines()[0] if detail else exc}",
                    "页面内的目标节点可能不是 Element（如文本节点），或页面结构在采集后变了",
                )
            return result


    def close(self) -> None:
        self._ws.close()


# ---------------------------------------------------------------------------
# 树采集
# ---------------------------------------------------------------------------


def _ax_value(node: dict[str, Any], key: str) -> Any:
    """取 CDP 的 ``{value: ...}`` 包装值。

    ``Accessibility.getFullAXTree`` 的字段都是 ``AXValue`` 对象，
    但 ``properties`` 里的同名项有时已经是裸值，两种都要能吃。
    """
    v = node.get(key)
    if isinstance(v, dict):
        return v.get("value")
    return v


def _cdp_role(node: dict[str, Any]) -> tuple[Role, str]:
    raw = str(_ax_value(node, "role") or "")
    return _CDP_ROLE_MAP.get(raw, Role.UNKNOWN), raw


def _label_of(node: dict[str, Any]) -> str:
    name = _ax_value(node, "name")
    if name:
        return str(name).strip()
    # 输入框的当前值比 name 更有信息量（name 常是 placeholder）
    value = _ax_value(node, "value")
    return str(value).strip() if isinstance(value, (str, int, float)) else ""


def _cdp_actions(role: Role, props: dict[str, Any]) -> tuple[str, ...]:
    """该节点在 **CDP 通道** 上能接受哪些动作。

    与 AX / UIA 的 ``actions`` 保持同一个词表（``press`` / ``focus`` /
    ``type_text``），但**绝不报 ``set_value``**：``mcp_server._CDP_ACTIONS``
    里没有它，``act(c0, 'set_value')`` 会直接退货。DOM 侧赋值走的是
    ``type_text``（设 value 再派发 input/change），两者不能混为一谈。
    也不报 ``click``：那是坐标注入动作名，与 ``press`` 语义重叠且不走本通道。

    ``disabled`` 的控件一律不报：点了也没反应，报出来只会让模型重试。
    """
    if props.get("disabled") is True:
        return ()
    out: list[str] = []
    if role in _CDP_PRESSABLE_ROLES:
        out.append("press")
    # ``focusable`` 属性存在时以它为准（Chrome 对 ``tabindex`` / 隐藏元素算得准），
    # 缺失才退回角色白名单——缺属性不能当成「不可聚焦」。
    focusable = props.get("focusable")
    if focusable is None:
        focusable = role in _CDP_FOCUSABLE_ROLES
    if focusable:
        out.append("focus")
    if role in _CDP_EDITABLE_ROLES and props.get("readonly") is not True:
        out.append("type_text")
    return tuple(out)


def _nodes_to_tree(
    raw_nodes: list[dict[str, Any]], origin: Rect | None, scale: float
) -> tuple[TreeNode, dict[str, Any]]:
    """把扁平节点表还原成树。返回 (根节点, id → 原始节点)。

    CDP 的节点表是扁平的 ``nodeId`` / ``childIds``，且**不保证顺序**，
    所以先建索引再自顶向下组装。
    """
    by_id: dict[str, dict[str, Any]] = {str(n.get("nodeId")): n for n in raw_nodes}
    parent: dict[str, str] = {}
    for nid, n in by_id.items():
        for c in n.get("childIds") or []:
            parent[str(c)] = nid

    index: dict[str, Any] = {}

    def build(nid: str, depth: int) -> TreeNode:
        n = by_id[nid]
        role, raw = _cdp_role(n)
        node = TreeNode(element_id="", role=role, real_role=raw, label=_label_of(n))
        # 未映射角色（paragraph / StaticText / none …）是网页里最多的东西。
        # 有名字无子节点的当文本看，否则保留 UNKNOWN 交给透明容器提升。
        if role is Role.UNKNOWN and not (n.get("childIds") or []) and node.label:
            node.role = Role.TEXT
        props = {str(_ax_value(p, "name")): _ax_value(p, "value") for p in (n.get("properties") or [])}
        if "focused" in props:
            node.focused = bool(props["focused"])
        if "disabled" in props:
            node.enabled = not bool(props["disabled"])
        if "value" in props and isinstance(props["value"], (str, int, float)):
            node.value = str(props["value"])
        # ``has_action`` 与 ``actions`` 同源：只给「真能执行」的动作数着，
        # 不再用 ``focusable`` 单独置位——可聚焦不等于 ``act`` 有事可做。
        node.actions = _cdp_actions(node.role, props)
        node.has_action = bool(node.actions)

        # 位置：先占位，采集完统一由 _fill_boxes 补（DOM.getBoxModel 要额外请求）
        backend = n.get("backendDOMNodeId")
        if backend is not None:
            node.elements_ref = {"backendNodeId": backend, "nodeId": nid}
        index[nid] = n
        if depth >= 40:
            return node
        for c in n.get("childIds") or []:
            node.children.append(build(str(c), depth + 1))
        return node

    roots = [nid for nid in by_id if nid not in parent]
    if not roots:
        return TreeNode(element_id="", role=Role.UNKNOWN), index
    root = build(roots[0], 0)
    return root, index


def fetch_tree(
    port: int,
    target_id: str | None = None,
    *,
    timeout: float = 8.0,
    include_boxes: bool = True,
) -> tuple[TreeNode, Session, dict[str, Any]]:
    """采集一个页面 target 的无障碍树。

    返回 (根节点, 保持打开的 Session, 元信息)。Session 由调用方关闭——
    后续 ``act`` 需要复用同一个连接做 ``DOM.resolveNode`` / ``Runtime.callFunctionOn``。
    """
    targets = list_targets(port, timeout)
    if not targets:
        raise SayPilotError(
            ErrorCode.UNRESOLVABLE,
            f"端口 {port} 上没有页面 target",
            "浏览器可能只开了调试端口但没开页面；或该端口是其他应用的调试端点",
        )
    if target_id is not None:
        picked = [t for t in targets if target_id in (t.get("id"), t.get("title"), t.get("url"))]
        if not picked:
            raise SayPilotError(
                ErrorCode.WINDOW_NOT_FOUND,
                f"端口 {port} 上没有匹配 {target_id!r} 的页面",
                "用 list_windows 的 pid 定位浏览器后，按 title/url 关键字选择",
            )
        target = picked[0]
    else:
        target = targets[0]

    sess = Session(target["webSocketDebuggerUrl"], timeout=timeout)
    try:
        tree = sess.call("Accessibility.enable")
        del tree
        raw = sess.call("Accessibility.getFullAXTree")
        nodes = raw.get("nodes") or []
        if not nodes:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "该页面返回了空的无障碍树", "页面可能还没加载完"
            )
        # 页面原点（CSS px）与缩放：用 Page.getLayoutMetrics 取视口尺寸做粗略换算
        metrics = sess.call("Page.getLayoutMetrics")
        css = metrics.get("cssVisualViewport") or {}
        origin = Rect(float(css.get("pageX", 0)), float(css.get("pageY", 0)),
                      float(css.get("clientWidth", 0)), float(css.get("clientHeight", 0)))
        root, index = _nodes_to_tree(nodes, origin, 1.0)
        if include_boxes:
            _fill_boxes(sess, index, limit=MAX_CDP_NODES)
            _apply_boxes(root, index)
        meta = {
            "port": port,
            "target_id": target.get("id"),
            "title": target.get("title"),
            "url": target.get("url"),
            "node_count": len(nodes),
            "css_viewport": origin.to_dict(),
        }
        return root, sess, meta
    except Exception:
        sess.close()
        raise


def _fill_boxes(sess: Session, index: dict[str, Any], limit: int = 200) -> None:
    """给有 backendNodeId 的节点补包围盒（CSS px，相对页面原点）。

    ``DOM.getBoxModel`` 一次一个节点，逐个查会慢；所以只查「有语义」的节点，
    且总数封顶。纯文本与透明容器（role=none/generic）跳过——它们的框
    对定位没有意义，而它们往往占节点总数的九成。
    """
    done = 0
    for nid, n in index.items():
        if done >= limit:
            break
        backend = n.get("backendDOMNodeId")
        role, _ = _cdp_role(n)
        # 文本节点的框很有用（模型能据此知道「这段字在哪」），
        # 但不能占满配额：它们是网页里数量最多的一类，且很少被点击。
        if backend is None or role is Role.WEB_AREA:
            continue
        if role is Role.TEXT and done >= limit // 2:
            continue
        if role is Role.UNKNOWN and _has_named_child(n, index):
            # 透明容器：框就是子节点框的并集，自己不用查
            continue
        try:
            box = sess.call("DOM.getBoxModel", {"backendNodeId": backend})
        except SayPilotError:
            continue
        quad = (box.get("model") or {}).get("content") or []
        if len(quad) < 8:
            continue
        xs, ys = quad[0::2], quad[1::2]
        n["_rect"] = Rect(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
        done += 1


# ---------------------------------------------------------------------------
# 对外：探测 + 采集
# ---------------------------------------------------------------------------


def available(ports: Iterable[int] = DEFAULT_PORTS) -> dict[str, Any]:
    """探测哪些端口上真的有可用的页面 target。给 ``get_ui_tree`` 做决策用。"""
    found = discover(ports)
    return {
        "available": bool(found),
        "ports": sorted({t["port"] for t in found}),
        "targets": [
            {
                "port": t["port"],
                "id": t.get("id"),
                "title": t.get("title"),
                "url": t.get("url"),
            }
            for t in found
        ],
    }


def snapshot_tree(
    port: int, target_id: str | None = None, timeout: float = 8.0
) -> tuple[list[TreeNode], dict[str, Any]]:
    """采集并压平成对外输出的节点列表（含 bounds）。

    与 AX 通道的输出形状保持一致：``[TreeNode]`` + 元信息，
    由 ``mcp_server`` 统一分配 ``e*`` 编号。
    """
    root, sess, meta = fetch_tree(port, target_id, timeout=timeout)
    try:
        out: list[TreeNode] = []
        _flatten(root, out)
        return out, meta
    finally:
        sess.close()


def _has_named_child(node: dict[str, Any], index: dict[str, Any]) -> bool:
    """判断一个 UNKNOWN 节点是不是「透明容器」（子节点里有带名字的）。

    透明容器自己不需要框：它的可视区域由子节点决定，输出它只会让
    模型看到一个巨大的空框。
    """
    for c in node.get("childIds") or []:
        child = index.get(str(c))
        if child is not None and _label_of(child):
            return True
    return False


def _apply_boxes(root: TreeNode, index: dict[str, Any]) -> None:
    """把 ``_fill_boxes`` 查到的 ``_rect`` 回填到 TreeNode 上。

    这些矩形是 **CSS 像素（相对页面原点）**，与全局逻辑坐标不同系，
    仅供判断「可见/可点击」；真正的点击走 ``click_backend``，不需要坐标。
    """

    def walk(n: TreeNode) -> None:
        ref = n.elements_ref
        if isinstance(ref, dict):
            raw = index.get(str(ref.get("nodeId")))
            if raw and raw.get("_rect") is not None:
                n.bounds = raw["_rect"]
        for c in n.children:
            walk(c)

    walk(root)


def _flatten(node: TreeNode, out: list[TreeNode], depth: int = 0) -> None:
    if depth > 0 or node.role is not Role.WEB_AREA:
        out.append(node)
    for c in node.children:
        _flatten(c, out, depth + 1)
    if depth > 0:
        node.children = []


# ---------------------------------------------------------------------------
# 动作（DOM 侧，不产生系统级输入）
# ---------------------------------------------------------------------------


def click_backend(port: int, ws_url: str, backend_node_id: int, timeout: float = 8.0) -> None:
    """在 DOM 层点击：``scrollIntoView`` + 元素 ``click()``。

    比坐标注入安全（不依赖前台窗口、不落到别的应用上），但只对
    ``HTMLElement`` 有效。失败时由调用方降级到坐标路径。
    """
    sess = Session(ws_url, timeout=timeout)
    try:
        obj = sess.call("DOM.resolveNode", {"backendNodeId": backend_node_id})
        oid = (obj.get("object") or {}).get("objectId")
        if not oid:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "无法把 DOM 节点解析成对象")
        res = sess.call(
            "Runtime.callFunctionOn",
            {
                "objectId": oid,
                "functionDeclaration": (
                    "function(){ this.scrollIntoView({block:'center'});"
                    " if (typeof this.click==='function'){ this.click(); return 'clicked'; }"
                    " return 'noop'; }"
                ),
                "returnByValue": True,
            },
        )
        result = (res.get("result") or {}).get("value")
        if result == "noop":
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED, "该 DOM 节点不是可点击元素"
            )
    finally:
        sess.close()


def focus_backend(port: int, ws_url: str, backend_node_id: int, timeout: float = 8.0) -> None:
    """在 DOM 层聚焦：只调 ``focus()``，**不点击**。

    早期版本把 ``focus`` 和 ``click`` 归到同一个分支，靠 ``click_backend`` 的
    「先 click 再 focus」兼容——结果是 ``act(c0, 'focus')`` 真的点了一下元素。
    focus 与 click 的副作用完全不同（前者只移焦点，后者可能提交表单/跳转链接），
    两者必须分开实现，否则「我只是想聚焦」会变成一次不可撤销的操作。
    """
    sess = Session(ws_url, timeout=timeout)
    try:
        obj = sess.call("DOM.resolveNode", {"backendNodeId": backend_node_id})
        oid = (obj.get("object") or {}).get("objectId")
        if not oid:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "无法把 DOM 节点解析成对象")
        res = sess.call(
            "Runtime.callFunctionOn",
            {
                "objectId": oid,
                "functionDeclaration": (
                    "function(){ if (typeof this.focus!=='function') return 'noop';"
                    " this.focus(); return 'focused'; }"
                ),
                "returnByValue": True,
            },
        )
        if (res.get("result") or {}).get("value") == "noop":
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED, "该 DOM 节点不可聚焦"
            )
    finally:
        sess.close()


def _call_on_node(sess: "Session", backend_node_id: int, body: str) -> Any:
    """把 ``body`` 包成 ``function(){...}`` 并在节点上调用，返回 JS 结果值。"""
    obj = sess.call("DOM.resolveNode", {"backendNodeId": backend_node_id})
    oid = (obj.get("object") or {}).get("objectId")
    if not oid:
        raise SayPilotError(ErrorCode.UNRESOLVABLE, "无法把 DOM 节点解析成对象")
    res = sess.call(
        "Runtime.callFunctionOn",
        {
            "objectId": oid,
            "functionDeclaration": "function(){ " + body + " }",
            "returnByValue": True,
        },
    )
    return (res.get("result") or {}).get("value")


def secondary_click_backend(
    port: int, ws_url: str, backend_node_id: int, double: bool = False, timeout: float = 8.0
) -> None:
    """右键或双击。

    * 右键派发 ``contextmenu``（``MouseEvent``，``bubbles``），不依赖 ``this.click()``
      —— ``click()`` 只产生主键语义，右键菜单由 ``contextmenu`` 事件驱动。
    * 双击派发 ``dblclick``，同时补两次 ``click``（``detail`` 递增），
      因为部分组件只监听 ``click`` 靠 ``detail`` 判双击。
    """
    if double:
        body = (
            "this.scrollIntoView({block:'center'});"
            "var r=this.getBoundingClientRect();"
            "var o={bubbles:true,cancelable:true,view:window,"
            "clientX:r.left+r.width/2,clientY:r.top+r.height/2};"
            "this.dispatchEvent(new MouseEvent('click',Object.assign({detail:1},o)));"
            "this.dispatchEvent(new MouseEvent('click',Object.assign({detail:2},o)));"
            "this.dispatchEvent(new MouseEvent('dblclick',Object.assign({detail:2},o)));"
            "return 'dblclick';"
        )
    else:
        body = (
            "this.scrollIntoView({block:'center'});"
            "var r=this.getBoundingClientRect();"
            "this.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,cancelable:true,"
            "view:window,clientX:r.left+r.width/2,clientY:r.top+r.height/2,button:2}));"
            "return 'contextmenu';"
        )
    sess = Session(ws_url, timeout=timeout)
    try:
        if _call_on_node(sess, backend_node_id, body) is None:
            raise SayPilotError(ErrorCode.ACTION_UNSUPPORTED, "DOM 事件派发失败")
    finally:
        sess.close()


def scroll_backend(
    port: int, ws_url: str, backend_node_id: int, dy: int, dx: int = 0, timeout: float = 8.0
) -> dict[str, Any] | None:
    """滚到目标元素可见，再额外滚 ``dy`` 个可视区高度。

    为什么要分两步：``scrollIntoView`` 只保证元素进入视野，调用方说「往下滚」
    通常想越过当前屏，所以再按 ``window.innerHeight`` 的倍数滚。

    实现故意用**页面滚动容器**（找不到就退回 window），而不是元素自身的 scrollTop：
    大多数网页的滚动体是 document 或某个祖先 ``overflow:auto`` 容器。

    四条来自真机缺陷的约束：

    1. **``this`` 可能不是 Element**。无障碍树里文本节点的 ``backendDOMNodeId``
       指向 ``#text``，对文本节点调 ``scrollIntoView`` 直接抛
       ``TypeError: el.scrollIntoView is not a function``。真机实测这条异常被
       ``Session.call`` 当成「成功但值为 None」漏过去，滚动一动不动却报 ok。
       这里先回退到 ``parentElement``。
    2. **必须回读滚动位置**。``scrollTo`` 到了边界不会报错，只是不动；
       不回读就会把「没动」报成成功，调用方继续往下走并在下一步莫名失败。
    3. **``behavior:'instant'``**。页面若设了 ``scroll-behavior: smooth``，
       两参数形式的 ``scrollBy`` 会启动动画，立刻回读只能读到起点，
       会把「正在滚」误判成「到边界」。
    4. **只在目标确实看不见时才 ``scrollIntoView``**。``block:'start'`` 会把
       元素所在的滚动容器**拉回顶部**；对同一个元素连续滚动时，每次都先归零
       再叠加位移，永远到不了底。真机实测连滚 11 次都没碰到下边界，
       而单次滚动看起来完全正常。
    """
    body = (
        # 文本节点没有 scrollIntoView / closest，只能靠 parentElement
        "var el=(this&&this.nodeType===1)?this:(this&&this.parentElement);"
        "if(!el) return {moved:false,target:'none',before:[0,0],after:[0,0]};"
        "var sc=el;"
        "while(sc && sc!==document.body){"
        "  var st=getComputedStyle(sc);"
        "  if(/(auto|scroll)/.test(st.overflowY) || /(auto|scroll)/.test(st.overflowX)) break;"
        "  sc=sc.parentElement;"
        "}"
        "var t=(sc && sc!==document.body) ? sc : null;"
        "var isWin=!t;"
        "var vr=isWin?{left:0,top:0,"
        "  right:window.innerWidth,bottom:window.innerHeight}:t.getBoundingClientRect();"
        "var er=el.getBoundingClientRect();"
        "var seen=er.bottom>vr.top && er.top<vr.bottom && er.right>vr.left && er.left<vr.right;"
        "if(!seen && typeof el.scrollIntoView==='function')"
        "  el.scrollIntoView({block:'center',behavior:'instant'});"
        f"var dy={int(dy)}, dx={int(dx)};"
        "var before=isWin?[window.scrollX,window.scrollY]:[t.scrollLeft,t.scrollTop];"
        "if(isWin){"
        "  window.scrollTo({left:before[0]+dx*0.8*window.innerWidth,"
        "                   top:before[1]+dy*0.8*window.innerHeight,"
        "                   behavior:'instant'});"
        "} else {"
        "  t.scrollTo({left:before[0]+dx*0.8*t.clientWidth,"
        "              top:before[1]+dy*0.8*t.clientHeight,"
        "              behavior:'instant'});"
        "}"
        "var after=isWin?[window.scrollX,window.scrollY]:[t.scrollLeft,t.scrollTop];"
        "return {moved:(before[0]!==after[0]||before[1]!==after[1]),"
        "        target:isWin?'window':'element', before:before, after:after};"
    )
    sess = Session(ws_url, timeout=timeout)
    try:
        res = _call_on_node(sess, backend_node_id, body)
    finally:
        sess.close()
    if not isinstance(res, dict) or "moved" not in res:
        # 拿不到读数就不冒充读数：既不说成功也不说失败。
        return None
    if not res.get("moved"):
        before = res.get("before") or [0, 0]
        after = res.get("after") or [0, 0]
        raise SayPilotError(
            ErrorCode.AT_EDGE,
            f"CDP 滚动没有产生位移（{res.get('target')} "
            f"{before[1]}→{after[1]}），已到边界或该容器根本没有可滚内容",
            "这是终态结论：不需要重试，也不需要换通道——换个可滚祖先或换目标元素才有意义",
        )
    return res



def type_backend(
    port: int, ws_url: str, backend_node_id: int, text: str, timeout: float = 8.0
) -> None:
    """在 DOM 层输入：聚焦 + 设置 value + 派发 input/change 事件。

    直接设 ``value`` 不会触发框架的受控更新，所以补派事件——
    这是 CDP 输入与系统级键盘输入最大的行为差异，必须显式处理。
    """
    sess = Session(ws_url, timeout=timeout)
    try:
        obj = sess.call("DOM.resolveNode", {"backendNodeId": backend_node_id})
        oid = (obj.get("object") or {}).get("objectId")
        if not oid:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "无法把 DOM 节点解析成对象")
        payload = json.dumps(text)
        del payload
        sess.call(
            "Runtime.callFunctionOn",
            {
                "objectId": oid,
                "functionDeclaration": (
                    "function(t){ this.focus();"
                    " if ('value' in this) { this.value = t; }"
                    " else { this.textContent = t; }"
                    " this.dispatchEvent(new Event('input',{bubbles:true}));"
                    " this.dispatchEvent(new Event('change',{bubbles:true}));"
                    " return true; }"
                ),
                "arguments": [{"value": text}],
                "returnByValue": True,
            },
        )
    finally:
        sess.close()


def wait_ms(ms: int) -> None:
    time.sleep(ms / 1000.0)
