"""Windows 平台分支的契约测试。

这套用例的价值在于**不依赖宿主平台**：把平台裁决钉在 win32 上，
再断言分派到的实现与拒绝路径正确。它锁的是「Windows 上会走哪条路」，
而不是「Windows 真机点了会不会成功」——后者只能真机验证。

为什么必须有它：``conftest`` 把默认裁决钉在 macOS（为了让历史用例在任何宿主上
都能跑），这会让 Windows 分支永远覆盖不到。没有这个文件，Windows 移植一旦
回退成 macOS 分派，全量测试依然全绿。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from computer_use import mcp_server as srv
from computer_use import permissions as perm_mod
from computer_use import platform as plat_mod
from computer_use import windows as win_mod
from computer_use.types import (
    ComputerUseError,
    ErrorCode,
    Point,
    Rect,
    Role,
    TreeNode,
    WindowInfo,
)
from computer_use.vision import capture, cdp, coords

WIN = WindowInfo(window_id=4321, pid=88, app="chrome", title="t", bounds=Rect(0, 0, 800, 600))


@pytest.fixture
def on_windows(monkeypatch):
    """把平台裁决切成 Windows，并替换掉真实注入/截图实现。"""
    monkeypatch.setattr(plat_mod, "WINDOWS", True, raising=False)
    monkeypatch.setattr(plat_mod, "MACOS", False, raising=False)
    for cap in ("accessibility", "screenshot", "input", "observer", "window_enum"):
        monkeypatch.setattr(plat_mod, f"can_{cap}", lambda: False)
    monkeypatch.setattr(plat_mod, "can_screenshot", lambda: True)
    monkeypatch.setattr(plat_mod, "can_input", lambda: True)
    monkeypatch.setattr(plat_mod, "can_window_enum", lambda: True)

    monkeypatch.setattr(coords, "_PLATFORM_OVERRIDE", "win", raising=False)
    monkeypatch.setattr(capture, "_PLATFORM_OVERRIDE", "win", raising=False)
    monkeypatch.setattr(win_mod, "_IMPL_OVERRIDE", "win", raising=False)
    return monkeypatch


# ---------------------------------------------------------------------------
# 能力探测：Windows 有截图/注入/枚举 + UIA，但没有 AX 与变更订阅
# ---------------------------------------------------------------------------


def test_windows_has_no_accessibility_tree():
    """``can_accessibility`` 问的是**AX**，不是「有没有语义树」。

    Windows 走 UIA（``can_uia``）：同样是语义通道，但是一套完全不同的 IPC 与
    元素模型，不能拿 AX 的实现去套。所以这两个能力判定在 Windows 上永远为假，
    而 ``can_uia`` 在 Windows 上为真——两者不矛盾，不要拿其中一个否掉另一个。

    这里断言的是 ``platform.py`` 的静态判定，不碰真机。
    """
    assert plat_mod.can_accessibility() is plat_mod.MACOS
    assert plat_mod.can_observer() is plat_mod.MACOS


def test_require_accessibility_fails_with_platform_code(on_windows):
    monkeypatch = on_windows
    monkeypatch.setattr(plat_mod, "can_accessibility", lambda: False)
    with pytest.raises(ComputerUseError) as ei:
        plat_mod.require_accessibility()
    # 必须是「平台不支持」而不是「权限被拒」：后者会让调用方去改系统设置，
    # 而 Windows 上那里根本没有这个开关。
    assert ei.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert "UIA" in (ei.value.hint or "")


def test_require_observer_points_to_polling(on_windows):
    monkeypatch = on_windows
    monkeypatch.setattr(plat_mod, "can_observer", lambda: False)
    with pytest.raises(ComputerUseError) as ei:
        plat_mod.require_observer()
    assert ei.value.code is ErrorCode.PLATFORM_UNSUPPORTED
    assert "get_ui_tree" in (ei.value.hint or "")


# ---------------------------------------------------------------------------
# 分派：Windows 上必须走 SendInput / PrintWindow，而不是 Quartz / screencapture
# ---------------------------------------------------------------------------


def test_click_dispatches_to_sendinput(on_windows):
    monkeypatch = on_windows
    seen = []
    monkeypatch.setattr(coords, "_win_click", lambda p, b, d: seen.append((p, b, d)))

    def boom(*a, **kw):
        raise AssertionError("Windows 上不该调用 CGEvent 实现")

    monkeypatch.setattr(coords, "_mac_click", boom)
    coords.click(Point(10, 20))
    assert seen and seen[0][0] == Point(10, 20)


def test_key_combo_dispatches_to_sendinput(on_windows):
    monkeypatch = on_windows
    seen = []
    monkeypatch.setattr(coords, "_win_key_combo", lambda keys, mods: seen.append((keys, mods)))
    monkeypatch.setattr(
        coords, "_mac_key_combo", lambda *a, **kw: pytest.fail("不该走 CGEvent")
    )
    coords.key_combo(None, ["t"], flags="cmd+shift")
    # cmd 在 Windows 上映射到 ctrl，但语义翻译不在这一层做：这里只要求修饰键被正确解析
    assert seen[0][0] == ["t"] and set(seen[0][1]) == {"cmd", "shift"}


def test_type_text_dispatches_to_unicode_injection(on_windows):
    monkeypatch = on_windows
    seen = []
    monkeypatch.setattr(coords, "_win_type_text", lambda t: seen.append(t))
    monkeypatch.setattr(coords, "_mac_type_text", lambda *a: pytest.fail("不该走剪贴板路径"))
    coords.type_text("中文 abc")
    assert seen == ["中文 abc"]


def test_capture_dispatches_to_printwindow(on_windows, tmp_path):
    monkeypatch = on_windows
    monkeypatch.setattr(plat_mod, "require_screenshot", lambda: None)
    monkeypatch.setattr(plat_mod, "can_screenshot", lambda: True)
    import computer_use.permissions as perm_mod

    monkeypatch.setattr(perm_mod, "require_screen_recording", lambda: None)
    monkeypatch.setattr(capture, "get_window", lambda wid: WIN)
    seen = []

    def fake_win(wid, fmt, out):
        seen.append((wid, fmt))

    monkeypatch.setattr(capture, "_shoot_win", fake_win)
    monkeypatch.setattr(capture, "_shoot_mac", lambda *a: pytest.fail("不该调 screencapture"))
    capture._shoot(4321, "png", tmp_path / "x.png")
    assert seen == [(4321, "png")]


def test_shoot_win_bitmap_size_equals_window_rect(on_windows, tmp_path, monkeypatch):
    """``_shoot_win`` 的位图尺寸必须与 ``_window_rect`` 完全一致。

    这不是形式检查：``verify_scale`` 的按像素判据要求
    ``pixel_width == bounds.width × s_h``。Windows 上两者都出自
    ``_window_rect(hwnd)``（优先 ``DWMWA_EXTENDED_FRAME_BOUNDS``）才恒成立。

    一旦有人把截图改成 ``GetWindowRect``（会把阴影算进去、四周各多 7~8px）
    而枚举仍用 DWM 边界，drift 就是每边 7~8px，新判据会把**每张** Windows 截图
    都判成「包进了阴影」；反过来，若为了兼容而放宽判据，macOS 那次真实的
    宽度补边又会漏网。两头都错，所以这条不变量要钉住。
    """
    import ctypes
    import types

    rect = Rect(120.0, 80.0, 40.0, 30.0)
    monkeypatch.setattr(win_mod, "_window_rect", lambda hwnd: rect)
    monkeypatch.setattr(win_mod, "_ensure_dpi_aware", lambda: None)

    class _Fn:
        """可调用且允许挂 ``argtypes``/``restype`` 的 win32 函数替身。"""

        def __init__(self, fn):
            self._fn = fn
            self.argtypes = None
            self.restype = None

        def __call__(self, *a):
            return self._fn(*a)

    def _get_dibits(dc, bitmap, start, lines, buf, info, usage):
        ctypes.memset(buf, 0x80, 40 * 30 * 4)
        return 30

    user32 = types.SimpleNamespace(
        GetWindowDC=_Fn(lambda h: 1),
        ReleaseDC=_Fn(lambda h, dc: 1),
        GetDC=_Fn(lambda h: 1),
        PrintWindow=_Fn(lambda h, dc, flag: 1),
    )
    gdi32 = types.SimpleNamespace(
        CreateCompatibleDC=_Fn(lambda dc: 2),
        CreateCompatibleBitmap=_Fn(lambda dc, w, h: 3),
        SelectObject=_Fn(lambda dc, obj: 4),
        DeleteObject=_Fn(lambda obj: 1),
        DeleteDC=_Fn(lambda dc: 1),
        GetDIBits=_Fn(_get_dibits),
    )
    monkeypatch.setattr(
        ctypes, "windll", types.SimpleNamespace(user32=user32, gdi32=gdi32), raising=False
    )

    out = tmp_path / "win.png"
    capture._shoot_win(1234, "png", out)
    assert capture._image_size(out) == (40, 30)

    local = tmp_path / "crop.png"
    capture._shoot_win(1234, "png", local, crop=(rect, Rect(130, 84, 12, 8)))
    assert capture._image_size(local) == (12, 8)
    with pytest.raises(ComputerUseError, match="已移动"):
        capture._shoot_win(1234, "png", local, crop=(WIN.bounds, Rect(0, 0, 12, 8)))

    # 与 capture_window 同一条构造路径：scale 由输出宽反推
    cap = capture.Capture(
        path=out,
        window=WIN.__class__(1234, 88, "app", "t", rect),
        pixel_width=40,
        pixel_height=30,
        scale=40 / rect.width,
    )
    assert capture.coordinate_problem(cap) is None


def test_activate_without_click_is_rejected(on_windows):
    """Windows 没有 AXRaise 的等价物：静默置焦做不到，必须直接拒绝。"""
    monkeypatch = on_windows
    monkeypatch.setattr(coords, "_ensure_input_desktop", lambda: None, raising=False)
    target = type("T", (), {"native": None, "window": WIN, "element_id": "v0"})()
    with pytest.raises(ComputerUseError) as ei:
        coords.activate_native(target, allow_click=False)
    assert ei.value.code is ErrorCode.NOT_QUIET_CAPABLE


def test_window_enum_dispatches_to_user32(on_windows):
    monkeypatch = on_windows
    monkeypatch.setattr(plat_mod, "require_window_enum", lambda: None)
    monkeypatch.setattr(win_mod, "_list_windows_user32", lambda off: [WIN])
    monkeypatch.setattr(win_mod, "_list_windows_cg", lambda off: pytest.fail("不该走 CGWindowList"))
    assert win_mod.list_windows() == [WIN]


def test_drag_frames_use_normalized_absolute_coords(on_windows, monkeypatch):
    """Windows 拖拽的中间帧必须是 0..65535 的归一化坐标，且带 VIRTUALDESK。

    ``MOUSEEVENTF_ABSOLUTE`` 的坐标空间是 0..65535，不是像素；且**单独使用时
    只映射主屏**，副屏挂在负 origin 时负坐标会被夹到 0。早期实现两错兼具：
    像素值直接塞进 ``dx``/``dy``、且不带 ``VIRTUALDESK``，于是中间 15 帧全塌到
    主屏左上角附近——按下/抬起各自带坐标不受影响，宿主侧表现是「按下了、
    抬起了，但什么都没拖到」，且不报任何错。
    """
    monkeypatch = on_windows
    monkeypatch.setattr(coords.time, "sleep", lambda s: None)
    monkeypatch.setattr(coords, "_win_move", lambda p: None)
    sent: list = []
    monkeypatch.setattr(coords, "_send", lambda *inputs: sent.extend(inputs))

    class _User32:
        def GetSystemMetrics(self, idx):  # noqa: N802 - 与 Win32 同名
            # 主屏 1920×1080，虚拟桌面 = 主屏（origin 0,0）
            return {0: 1920, 1: 1080, 76: 0, 77: 0, 78: 1920, 79: 1080}[idx]

        def SetCursorPos(self, x, y):  # noqa: N802
            return 1

    monkeypatch.setattr(coords, "_user32", lambda: _User32())

    start, end = Point(10, 20), Point(1910, 1060)
    coords._win_drag(start, end)

    moves = [
        e.u.mi for e in sent
        if int(e.u.mi.dwFlags) & coords._MOUSEEVENTF_MOVE
        and not int(e.u.mi.dwFlags) & coords._MOUSEEVENTF_LEFTDOWN
    ]
    assert len(moves) == coords.DRAG_STEPS
    for mi in moves:
        assert int(mi.dwFlags) & coords._MOUSEEVENTF_VIRTUALDESK, (
            "ABSOLUTE 必须同时带 VIRTUALDESK，否则只映射主屏"
        )
        assert 0 <= mi.dx <= 65535 and 0 <= mi.dy <= 65535, (
            f"绝对移动的坐标越界：({mi.dx}, {mi.dy})"
        )
    # 首帧不是起点（原地不动会被判成 click），末帧必须落在终点；都按归一化换算
    sx = start.x + (end.x - start.x) / coords.DRAG_STEPS
    assert abs(moves[0].dx - sx * 65535 / 1920) <= 2
    assert abs(moves[-1].dx - end.x * 65535 / 1920) <= 2
    assert moves[0].dx < moves[-1].dx


def test_absolute_move_maps_negative_origin_second_display(on_windows, monkeypatch):
    """副屏挂在主屏左侧（origin=-1920）时，负坐标不能被夹到 0。

    这是 ``VIRTUALDESK`` 存在的唯一理由：不带它时 ``MOUSEEVENTF_ABSOLUTE``
    只认识主屏，而 ``_win_move`` 用的是虚拟桌面坐标的 ``SetCursorPos``——
    两个坐标系一混，副屏上的拖拽起点会被搬到主屏左边缘。
    """
    monkeypatch = on_windows

    class _User32:
        def GetSystemMetrics(self, idx):  # noqa: N802
            # 虚拟桌面 x∈[-1920, 1920)，y∈[0, 1080)
            return {0: 1920, 1: 1080, 76: -1920, 77: 0, 78: 3840, 79: 1080}[idx]

    monkeypatch.setattr(coords, "_user32", lambda: _User32())
    mi = coords._move_input(Point(-960, 540)).u.mi
    assert int(mi.dwFlags) & coords._MOUSEEVENTF_VIRTUALDESK
    assert abs(mi.dx - 16384) <= 2, f"副屏中心应算成 1/4 处的 0..65535 值，实际 {mi.dx}"
    assert abs(mi.dy - 32768) <= 2

    # 主屏上的点换算不变（origin 不是 0 时旧实现会整个偏掉）
    mi2 = coords._move_input(Point(0, 0)).u.mi
    assert abs(mi2.dx - 32768) <= 2 and abs(mi2.dy - 0) <= 2


# ---------------------------------------------------------------------------
# 截图格式：Windows 只产出 png，且必须在入口就拒绝，不能等 GDI 位图取完
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fmt", ["jpeg", "jpg", "tiff"])
def test_windows_rejects_non_png_before_capture(on_windows, fmt):
    monkeypatch = on_windows
    monkeypatch.setattr(capture, "_shoot_win", lambda *a: pytest.fail("不该走到截图"))
    with pytest.raises(ComputerUseError) as ei:
        capture.normalize_format(fmt)
    assert ei.value.code is ErrorCode.UNRESOLVABLE
    assert "png" in (ei.value.hint or "")


def test_windows_normalize_keeps_png(on_windows):
    assert capture.normalize_format("png") == "png"
    assert capture.normalize_format(None) == "png"


# ---------------------------------------------------------------------------
# 注入失败的错误语义：Win32 错误码要翻译成可执行的下一步
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("err", [0, 5])
def test_inject_hint_mentions_next_step(err):
    hint = coords._inject_hint(err)
    assert hint
    # 两种错误都要给出「换一条路」，而不是让调用方反复重试同一个动作
    assert ("桌面" in hint) or ("CDP" in hint) or ("权限" in hint)


# ---------------------------------------------------------------------------
# 通道优先级：CDP 必须在「平台没有 AX → 直接视觉」之前
# ---------------------------------------------------------------------------


class _FakeCap:
    """视觉通道的替身：只给降级路径需要的字段。"""

    def __init__(self, window: WindowInfo = WIN, scale: float = 2.0):
        self.window = window
        self.scale = scale
        self.pixel_width = int(window.bounds.width * scale)
        self.pixel_height = int(window.bounds.height * scale)
        self.path = Path("/dev/null")

    def pixel_to_logical(self, x, y):
        return Point(self.window.bounds.x + x / self.scale,
                     self.window.bounds.y + y / self.scale)

    def to_dict(self):
        return {"path": "/dev/null", "scale": self.scale}


def test_windows_reaches_cdp_before_visual_fallback(on_windows, monkeypatch):
    """Windows 上 ``can_accessibility()`` 恒假，CDP 不能被那个分支截走。

    这是真 bug 的回归锁：曾经的顺序是「UIA → 没有 AX 就返回视觉」，而
    Windows 恰恰永远没有 AX，于是开 ``--remote-debugging-port`` 的浏览器
    也只能拿到一张截图。CDP 是绕开桌面边界（注入要前台、截图要看得见桌面）
    的唯一通道，丢了它不是性能问题而是功能缺失。
    """
    monkeypatch.setattr(plat_mod, "can_uia", lambda: True)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: WIN)
    chrome = WindowInfo(9, 77, "Google Chrome", "t", Rect(0, 0, 800, 600))
    monkeypatch.setattr(win_mod, "list_windows_by_pid", lambda pid: [chrome])
    monkeypatch.setattr(cdp, "open_ports", lambda ports=cdp.DEFAULT_PORTS: [9222])
    monkeypatch.setattr(
        cdp, "claim",
        lambda ports, *, pid, bounds, title="", timeout=2.0: (
            9222, {"id": "TAB-1", "title": title, "url": ""}, ""
        ),
    )
    nodes = [TreeNode(element_id="", role=Role.BUTTON, label="搜索",
                      elements_ref={"backendNodeId": 11, "nodeId": "2"})]
    monkeypatch.setattr(
        cdp, "snapshot_tree",
        lambda p, tid=None, timeout=8.0: (
            nodes, {"port": p, "node_count": len(nodes), "target_id": "TAB-1"}),
    )
    monkeypatch.setattr(
        srv.vision_capture, "capture_window",
        lambda *a, **kw: pytest.fail("CDP 可用时不该先截图"),
    )

    out = srv.ComputerUse().get_ui_tree(window_id=9)
    assert out["channel"] == "cdp"
    assert out["roots"][0]["id"] == "c0"


# ---------------------------------------------------------------------------
# 权限自述：``ok`` 必须在 Windows 上表达「UIA 或截图任一可用」
# ---------------------------------------------------------------------------


def test_permissions_ok_on_windows_counts_uia(on_windows, monkeypatch):
    """只靠 UIA 就该判定「能开工」。

    ``accessibility`` 在 Windows 上永远是 False（系统没这套接口），沿用
    macOS 的 ``accessibility and screen_recording`` 会让 ``ok`` 恒假，
    而 ``permissions`` 工具的返回值正是靠它告诉调用方能不能开工。
    """
    monkeypatch.setattr(perm_mod, "check_accessibility", lambda: False)
    monkeypatch.setattr(perm_mod, "check_screen_recording", lambda: False)
    monkeypatch.setattr(plat_mod, "can_uia", lambda: True)

    state = perm_mod.inspect()
    assert state.ok is True
    assert "UI Automation" in state.note
    assert "暂未实现 UIA" not in state.note


def test_permissions_ok_on_windows_needs_one_channel(on_windows, monkeypatch):
    monkeypatch.setattr(perm_mod, "check_accessibility", lambda: False)
    monkeypatch.setattr(perm_mod, "check_screen_recording", lambda: False)
    monkeypatch.setattr(plat_mod, "can_uia", lambda: False)

    assert perm_mod.inspect().ok is False


def test_permissions_ok_on_macos_is_unchanged(monkeypatch):
    """macOS 判定不能被 Windows 分支带着跑偏：两条通道缺一不可。"""
    monkeypatch.setattr(perm_mod, "check_accessibility", lambda: True)
    monkeypatch.setattr(perm_mod, "check_screen_recording", lambda: False)
    state = perm_mod.inspect()
    assert state.ok is False
    assert state.note == ""
