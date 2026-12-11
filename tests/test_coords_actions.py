"""坐标层新增动作的离线单测：修饰键、滚动参数、右键/双击、CDP backend。

真机验证（真实按键、真实滚动）不在这里，这里锁的是**参数解析与事件序列契约**。
用一个记录型 FakeQuartz 取代真 Quartz，断言发出去的每个事件。
"""

from __future__ import annotations

import pytest

from computer_use.vision import coords
from computer_use.types import ComputerUseError, ErrorCode


class _FakeQ:
    """记录型 Quartz 替身。只需要调用方用到的那几个符号。"""

    kCGHIDEventTap = "HID"
    kCGEventLeftMouseDown = "LMD"
    kCGEventLeftMouseUp = "LMU"
    kCGEventRightMouseDown = "RMD"
    kCGEventRightMouseUp = "RMU"
    kCGMouseButtonLeft = "L"
    kCGMouseButtonRight = "R"
    kCGMouseEventClickState = "clickState"
    kCGEventMouseMoved = "MOVE"
    kCGScrollEventUnitLine = "LINE"
    kCGScrollWheelEventScrollPhase = "scrollPhase"
    kCGScrollWheelEventIsContinuous = "isContinuous"

    def __init__(self):
        self.events: list[dict] = []

    # 键盘 -----------------------------------------------------------------
    def CGEventCreateKeyboardEvent(self, src, code, down):  # noqa: N802
        return {"kind": "key", "code": code, "down": down, "flags": 0}

    def CGEventSetFlags(self, evt, mask):  # noqa: N802
        evt["flags"] = mask
        return evt

    # 鼠标 -----------------------------------------------------------------
    def CGEventCreateMouseEvent(self, src, evt_type, point, button):  # noqa: N802
        return {
            "kind": "mouse",
            "type": evt_type,
            "point": point,
            "button": button,
            "clickState": 0,
        }

    def CGEventCreateScrollWheelEvent(self, src, unit, nargs, dy, dx):  # noqa: N802
        return {"kind": "scroll", "unit": unit, "dy": dy, "dx": dx}

    def CGEventSetIntegerValueField(self, evt, field, value):  # noqa: N802
        evt[field] = value
        return evt

    def CGEventPost(self, tap, evt):  # noqa: N802
        self.events.append(dict(evt))

    # 便捷查询 -------------------------------------------------------------
    def keys(self):
        return [e for e in self.events if e["kind"] == "key"]

    def scrolls(self):
        return [e for e in self.events if e["kind"] == "scroll"]

    def mouse_down(self):
        return [e for e in self.events if e["kind"] == "mouse" and e["type"] in ("LMD", "RMD")]


# --------------------------------------------------------------------------
# parse_combo：把用户输入拆成修饰键 + 主键
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "expr,mods,keys",
    [
        ("cmd+t", ["cmd"], ["t"]),
        ("cmd+shift+t", ["cmd", "shift"], ["t"]),
        ("cmd+shift+alt+ctrl+t", ["cmd", "shift", "alt", "ctrl"], ["t"]),
        ("CMD+T", ["cmd"], ["T"]),
        ("command+t", ["command"], ["t"]),
        ("cmd++=", ["cmd"], ["+", "="]),   # 主键本身是加号
        ("cmd t", ["cmd"], ["t"]),
        ("return", [], ["return"]),
        ("cmd+return", ["cmd"], ["return"]),
    ],
)
def test_parse_combo(expr, mods, keys):
    got_mods, got_keys = coords.parse_combo(expr)
    assert got_mods == mods
    assert got_keys == keys


def test_normalize_flags_orders_like_apple():
    assert coords.normalize_flags(["cmd", "shift", "ctrl"]) == "ctrl+shift+cmd"
    # 重复项去重
    assert coords.normalize_flags(["cmd", "command", "cmd"]) == "cmd"


# --------------------------------------------------------------------------
# key_combo：事件序列
# --------------------------------------------------------------------------


def test_key_combo_presses_all_modifiers():
    """回归：早期实现只取第一个修饰键，cmd+shift+t 实际按成 cmd+t。"""
    Q = _FakeQ()
    mods, keys = coords.parse_combo("cmd+shift+t")
    coords.key_combo(Q, keys, flags=mods)

    down_codes = [e["code"] for e in Q.keys() if e["down"]]
    up_codes = [e["code"] for e in Q.keys() if not e["down"]]

    # 修饰键 cmd=55 / shift=56 都必须按下
    assert 55 in down_codes and 56 in down_codes
    # 主键 t=17
    assert 17 in down_codes
    # 释放阶段：修饰键必须全部释放，且逆序（先释放后按的）
    assert up_codes.index(56) < up_codes.index(55)
    # down 与 up 数量一致
    assert len(down_codes) == len(up_codes)


def test_key_combo_sets_flags_mask():
    Q = _FakeQ()
    coords.key_combo(Q, ["t"], flags=["cmd", "shift"])
    # cmd(1<<20) | shift(1<<17)
    expected = (1 << 20) | (1 << 17)
    assert all(e["flags"] == expected for e in Q.keys())


def test_key_combo_validates_before_pressing():
    """主键非法时必须在按下任何修饰键**之前**报错。

    早期实现先按下 cmd 再解析主键，解析失败会让 cmd 卡在按下状态，整个系统失灵。
    """
    Q = _FakeQ()
    with pytest.raises(ComputerUseError):
        coords.key_combo(Q, ["不存在的键"], flags=["cmd"])
    assert Q.events == [], "校验失败时不应产生任何键盘事件"


def test_key_combo_unknown_modifier_raises():
    with pytest.raises(ComputerUseError) as ei:
        coords.key_combo(_FakeQ(), ["t"], flags=["hyper"])
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED
    assert "hyper" in ei.value.message


def test_key_combo_no_keys_raises():
    with pytest.raises(ComputerUseError):
        coords.key_combo(_FakeQ(), [], flags=["cmd"])


def test_key_combo_accepts_string_flags():
    Q = _FakeQ()
    coords.key_combo(Q, ["t"], flags="cmd+shift")
    assert {55, 56}.issubset({e["code"] for e in Q.keys() if e["down"]})


# --------------------------------------------------------------------------
# parse_scroll
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, (1, 0)),
        ("down", (1, 0)),
        ("up", (-1, 0)),
        ("right", (0, 1)),
        ("left", (0, -1)),
        ("down:5", (5, 0)),
        ("up:2", (-2, 0)),
        ("right:3", (0, 3)),
    ],
)
def test_parse_scroll(value, expected):
    assert coords.parse_scroll(value) == expected


def test_parse_scroll_bad_amount():
    with pytest.raises(ComputerUseError) as ei:
        coords.parse_scroll("down:abc")
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_parse_scroll_bad_direction():
    with pytest.raises(ComputerUseError) as ei:
        coords.parse_scroll("侧滚")
    assert "方向无效" in ei.value.message


# --------------------------------------------------------------------------
# scroll 事件
# --------------------------------------------------------------------------


def test_scroll_moves_pointer_first(monkeypatch):
    """滚轮事件不带坐标，作用对象是「指针下方的视图」，必须先移动指针。"""
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.scroll(coords.Point(100, 200), dy=1)
    kinds = [e["kind"] for e in Q.events]
    assert kinds[0] == "mouse" and Q.events[0]["type"] == "MOVE"
    assert any(k == "scroll" for k in kinds)
    assert kinds.index("mouse") < kinds.index("scroll")


def test_scroll_uses_line_unit_and_scales(monkeypatch):
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.scroll(coords.Point(0, 0), dy=2)
    ev = Q.scrolls()[0]
    assert ev["unit"] == "LINE"
    # 对外 dy>0 = 向下；原生约定负值才是向下
    assert ev["dy"] == -2 * coords.SCROLL_LINES_PER_TICK


def test_scroll_issues_multiple_ticks(monkeypatch):
    """分多次发小事件，避免应用对大单次滚动做阻尼。"""
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.scroll(coords.Point(0, 0), dy=1, lines=3)
    # 3 条带位移的 + 1 条 ended
    assert len(Q.scrolls()) == 4


def test_scroll_wraps_gesture_phases(monkeypatch):
    """没有相位标记的孤立滚轮事件会被 macOS 事件路由丢弃，必须包 Began/Ended。"""
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.scroll(coords.Point(0, 0), dy=1, lines=2)
    evs = Q.scrolls()
    assert [e["scrollPhase"] for e in evs] == [
        coords._SCROLL_PHASE["began"],
        coords._SCROLL_PHASE["changed"],
        coords._SCROLL_PHASE["ended"],
    ]
    assert all(e["isContinuous"] == 1 for e in evs)
    assert evs[-1]["dy"] == 0  # ended 只负责闭合，不带位移


# --------------------------------------------------------------------------
# click 的右键 / 双击
# --------------------------------------------------------------------------


def test_right_click_uses_right_events(monkeypatch):
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.click(coords.Point(5, 5), button="right")
    types = [e["type"] for e in Q.events]
    assert types == ["RMD", "RMU"]


def test_double_click_sets_click_state(monkeypatch):
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.click(coords.Point(5, 5), double=True)
    states = [e["clickState"] for e in Q.mouse_down()]
    assert states == [1, 2]


# --------------------------------------------------------------------------
# execute 动作分发
# --------------------------------------------------------------------------


@pytest.fixture
def fake_q(monkeypatch):
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    return Q


def _target():
    from computer_use.types import Role, Target

    return Target(kind="coord", element_id="v0", role=Role.BUTTON, label="ok")


def test_execute_right_click(fake_q):
    res = coords.execute(_target(), "right_click", None, coords.Point(1, 2))
    assert res.ok and "right click" in res.detail
    assert [e["type"] for e in fake_q.events] == ["RMD", "RMU"]


def test_execute_double_click(fake_q):
    res = coords.execute(_target(), "double_click", None, coords.Point(1, 2))
    assert "double click" in res.detail
    assert len(fake_q.mouse_down()) == 2


def test_execute_scroll_value(fake_q):
    res = coords.execute(_target(), "scroll", "down:2", coords.Point(1, 2))
    assert "dy=2" in res.detail
    assert fake_q.scrolls()


def test_execute_unknown_action(fake_q):
    with pytest.raises(ComputerUseError) as ei:
        coords.execute(_target(), "teleport", None, coords.Point(1, 2))
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_is_coord_action_covers_new_actions():
    for a in ("click", "right_click", "double_click", "scroll", "type_text", "key_press"):
        assert coords.is_coord_action(a)
    assert not coords.is_coord_action("set_value")