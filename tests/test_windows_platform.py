"""Windows 平台分支的契约测试。

这套用例的价值在于**不依赖宿主平台**：把平台裁决钉在 win32 上，
再断言分派到的实现与拒绝路径正确。它锁的是「Windows 上会走哪条路」，
而不是「Windows 真机点了会不会成功」——后者只能真机验证。

为什么必须有它：``conftest`` 把默认裁决钉在 macOS（为了让历史用例在任何宿主上
都能跑），这会让 Windows 分支永远覆盖不到。没有这个文件，Windows 移植一旦
回退成 macOS 分派，全量测试依然全绿。
"""

from __future__ import annotations

import pytest

from computer_use import platform as plat_mod
from computer_use import windows as win_mod
from computer_use.types import ComputerUseError, ErrorCode, Point, Rect, WindowInfo
from computer_use.vision import capture, coords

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
