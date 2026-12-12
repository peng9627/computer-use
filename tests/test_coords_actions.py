"""坐标层新增动作的离线单测：修饰键、滚动参数、右键/双击、CDP backend。

真机验证（真实按键、真实滚动）不在这里，这里锁的是**参数解析与事件序列契约**。
用一个记录型 FakeQuartz 取代真 Quartz，断言发出去的每个事件。
"""

from __future__ import annotations

import pytest

from computer_use.vision import coords
from computer_use.types import ComputerUseError, ErrorCode


class _FakePBItem:
    """假 ``NSPasteboardItem``：按 UTI 存字节。

    刻意**不**实现 ``copy``：真机上的 ``NSPasteboardItem`` 也没有 ``copyWithZone:``，
    调用会抛 ``NSInvalidArgumentException``。替身保持这个缺陷，才能镇住
    「用 copy() 做快照」的回退。
    """

    def __init__(self, data: dict[str, bytes] | None = None):
        self._data = dict(data or {})

    def types(self):
        return list(self._data)

    def dataForType_(self, uti):  # noqa: N802
        return self._data.get(uti)

    def setData_forType_(self, data, uti):  # noqa: N802
        self._data[uti] = data
        return True

    @staticmethod
    def alloc():
        class _Alloc:
            @staticmethod
            def init():
                return _FakePBItem()

        return _Alloc()


class _FakePB:
    """假 ``NSPasteboard``：只实现被测代码用到的方法。"""

    def __init__(self, items: list[_FakePBItem] | None = None):
        self.items: list[_FakePBItem] = (
            list(items) if items is not None else [_FakePBItem({"public.utf8-plain-text": b"saved"})]
        )
        self.written: list[list[_FakePBItem]] = []

    def pasteboardItems(self):  # noqa: N802
        return list(self.items)

    def clearContents(self):  # noqa: N802
        self.items = []

    def writeObjects_(self, objs):  # noqa: N802
        self.written.append(list(objs))
        self.items = list(objs)
        return True


class _FakeQ:
    """记录型 Quartz 替身。只需要调用方用到的那几个符号。"""

    kCGHIDEventTap = "HID"
    kCGEventLeftMouseDown = "LMD"
    kCGEventLeftMouseUp = "LMU"
    kCGEventRightMouseDown = "RMD"
    kCGEventRightMouseUp = "RMU"
    kCGEventOtherMouseDown = "OMD"
    kCGEventOtherMouseUp = "OMU"
    kCGMouseButtonLeft = "L"
    kCGMouseButtonRight = "R"
    kCGMouseButtonCenter = "C"
    kCGMouseEventClickState = "clickState"
    kCGEventMouseMoved = "MOVE"
    kCGEventLeftMouseDragged = "LMDrag"
    kCGEventRightMouseDragged = "RMDrag"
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
        return [e for e in self.events
                if e["kind"] == "mouse" and e["type"] in ("LMD", "RMD", "OMD")]

    def drags(self):
        return [e for e in self.events if e["kind"] == "mouse" and e["type"] in ("LMDrag", "RMDrag")]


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
    coords.click(coords.Point(5, 5), count=2)
    states = [e["clickState"] for e in Q.mouse_down()]
    assert states == [1, 2]


def test_triple_click_sets_click_state_to_three(monkeypatch):
    """三击必须把 clickState 递到 3。两次独立单击选不中整行。"""
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.click(coords.Point(5, 5), count=3)
    assert [e["clickState"] for e in Q.mouse_down()] == [1, 2, 3]


def test_middle_click_uses_other_mouse_events(monkeypatch):
    """中键必须走 kCGEventOtherMouseDown/Up（button=Center）。

    回归：把 button 参数填成 Center 但仍用 LeftMouseDown 是无效的——
    系统按事件类型派发，应用侧收到的是主键点击。
    """
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    coords.click(coords.Point(5, 5), button="middle")
    assert [e["type"] for e in Q.events] == ["OMD", "OMU"]
    assert {e["button"] for e in Q.events} == {"C"}


def test_click_rejects_unknown_button(monkeypatch):
    """拼错的按钮名不能默默变成右键——右键菜单是有副作用的界面变化。"""
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    with pytest.raises(ComputerUseError) as ei:
        coords.click(coords.Point(5, 5), button="centre")
    assert ei.value.code == ErrorCode.ACTION_UNSUPPORTED
    assert Q.events == []


@pytest.mark.parametrize("count", [0, -1, 4])
def test_click_rejects_out_of_range_count(monkeypatch, count):
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    with pytest.raises(ComputerUseError) as ei:
        coords.click(coords.Point(5, 5), count=count)
    assert ei.value.code == ErrorCode.ACTION_UNSUPPORTED
    assert Q.events == []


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


def test_execute_triple_click(fake_q):
    res = coords.execute(_target(), "triple_click", None, coords.Point(1, 2))
    assert "triple click" in res.detail
    assert len(fake_q.mouse_down()) == 3


def test_execute_middle_click(fake_q):
    res = coords.execute(_target(), "middle_click", None, coords.Point(1, 2))
    assert "middle click" in res.detail
    assert [e["type"] for e in fake_q.events] == ["OMD", "OMU"]


def test_execute_scroll_value(fake_q):
    res = coords.execute(_target(), "scroll", "down:2", coords.Point(1, 2))
    assert "dy=2" in res.detail
    assert fake_q.scrolls()


def test_execute_unknown_action(fake_q):
    with pytest.raises(ComputerUseError) as ei:
        coords.execute(_target(), "teleport", None, coords.Point(1, 2))
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_is_coord_action_covers_new_actions():
    for a in ("click", "right_click", "double_click", "middle_click", "triple_click",
              "scroll", "drag", "type_text", "key_press"):
        assert coords.is_coord_action(a)


# --------------------------------------------------------------------------
# drag：终点解析与事件序列
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("100,200", (100.0, 200.0)),
        (" 100 , 200 ", (100.0, 200.0)),
        ("-40,12.5", (-40.0, 12.5)),
    ],
)
def test_parse_drag_accepts_global_logical_coords(value, expected):
    p = coords.parse_drag(value)
    assert (p.x, p.y) == expected


def test_parse_drag_requires_value():
    """不给终点就等于「拖到未知位置」，必须拒绝而不是默认拖到原点。"""
    with pytest.raises(ComputerUseError) as ei:
        coords.parse_drag(None)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED
    assert "x,y" in (ei.value.hint or "")


@pytest.mark.parametrize("value", ["100", "100;", "a,b", "100,"])
def test_parse_drag_rejects_malformed(value):
    with pytest.raises(ComputerUseError) as ei:
        coords.parse_drag(value)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_drag_event_sequence(monkeypatch):
    """按下 → 15 帧 Dragged → 抬起，且抬起点必须是终点。

    三个失败点在真机上都是「看起来成功了但什么都没发生」：
    用 MouseMoved 当中间帧宿主不进入拖拽循环；抬起用起点会拖了又弹回；
    最后一帧坐标不等于终点则该控件收不到 drop。
    """
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    monkeypatch.setattr(coords.time, "sleep", lambda s: None)
    start, end = coords.Point(10, 20), coords.Point(110, 220)
    coords.drag(start, end)

    types = [e["type"] for e in Q.events]
    assert types[0] == "MOVE", "按下前必须先把指针移到起点"
    assert types[1] == "LMD"
    assert types[-1] == "LMU"
    assert types[-2] == "LMDrag"
    assert "MOVE" not in types[1:], "中间帧不能是 MouseMoved"

    frames = Q.drags()
    assert len(frames) == coords.DRAG_STEPS
    # 中间帧必须单调推进到终点
    assert frames[-1]["point"] == (end.x, end.y)
    assert frames[0]["point"] != (start.x, start.y), "首帧不能原地，否则会被判成 click"

    # 抬起用的是终点坐标
    assert Q.events[-1]["point"] == (end.x, end.y)
    assert Q.events[1]["point"] == (start.x, start.y)


def test_drag_right_button_uses_right_events(monkeypatch):
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    monkeypatch.setattr(coords.time, "sleep", lambda s: None)
    coords.drag(coords.Point(0, 0), coords.Point(5, 5), button="right")
    types = [e["type"] for e in Q.events]
    assert types[1] == "RMD" and types[-1] == "RMU"
    assert all(t == "RMDrag" for t in types[2:-1])


def test_execute_drag(fake_q, monkeypatch):
    monkeypatch.setattr(coords.time, "sleep", lambda s: None)
    res = coords.execute(_target(), "drag", "300,400", coords.Point(1, 2))
    assert res.ok and "drag" in res.detail
    assert (300.0, 400.0) in [e["point"] for e in fake_q.events]

    assert not coords.is_coord_action("set_value")


def test_mac_type_text_waits_before_restoring_clipboard(monkeypatch):
    """贴完必须等一会儿再还原剪贴板，否则文本静默丢失。

    还原得越早，目标应用读到旧剪贴板内容的概率越高。真机复现（文本编辑，
    冷启动进程，还原前不等待）：连续 4/4 次「type_text 返回 ok 但一个字没进去」；
    等待 0.02s 起稳定落地。这里锁的是「还原发生在 Cmd+V 之前还是之后」的顺序
    契约——顺序反了就是上面那种静默失败，而任何单测都看不出来。
    """
    order: list[str] = []
    Q = _FakeQ()
    monkeypatch.setattr(coords, "_Quartz", lambda: Q)
    monkeypatch.setattr(coords, "_snapshot_pasteboard", lambda: ["snap"])
    monkeypatch.setattr(coords, "_restore_pasteboard", lambda items: order.append("restore"))
    monkeypatch.setattr(coords.time, "sleep", lambda s: order.append(f"sleep:{s:.3f}"))

    class _Done:
        returncode = 0

    def fake_run(*a, **kw):
        order.append("pbcopy")
        return _Done()

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr(
        coords, "_mac_key_combo", lambda q, keys, flags=None: order.append(f"combo:{keys}")
    )

    coords._mac_type_text("hello")

    # 写入 → 稳定期 → 发 Cmd+V → 还原等待 → 还原
    assert order[0] == "pbcopy"
    assert order[1].startswith("sleep:")
    assert order[2] == "combo:['v']"
    assert order[3] == f"sleep:{coords.PASTE_RESTORE_DELAY_SEC:.3f}"
    assert order[-1] == "restore"
    idx_restore = len(order) - 1 - order[::-1].index("restore")
    assert idx_restore > order.index("combo:['v']"), "还原不能早于 Cmd+V"
    assert coords.PASTE_RESTORE_DELAY_SEC > 0


@pytest.fixture
def fake_pasteboard(monkeypatch):
    """用假的 NSPasteboard 顶替 AppKit：真机上无法断言「快照有没有拿到」。"""
    pb = _FakePB()
    fake_appkit = type("FakeAppKit", (), {
        "NSPasteboard": type(
            "NSPasteboard", (), {"generalPasteboard": staticmethod(lambda: pb)}
        ),
        "NSPasteboardItem": _FakePBItem,
    })
    monkeypatch.setitem(__import__("sys").modules, "AppKit", fake_appkit)
    return pb


def test_snapshot_does_not_rely_on_item_copy(fake_pasteboard):
    """快照不能用 ``NSPasteboardItem.copy()``：它没有 ``copyWithZone:``。

    真机上 ``item.copy()`` 抛 ``NSInvalidArgumentException``，让整个快照函数
    进 except 返回 None，而还原对 None 的处理是「什么都不做」——于是每次
    ``type_text`` 都把用户的剪贴板永久换成了粘贴文本（实测：写哨兵 →
    type_text → 哨兵消失）。这里锁的是「快照拿得到东西」。
    """
    snap = coords._snapshot_pasteboard()
    assert snap == [("public.utf8-plain-text", b"saved")]

    fake_pasteboard.items = [_FakePBItem({"a/b": b"x", "c/d": b"y"})]
    assert coords._snapshot_pasteboard() == [("a/b", b"x"), ("c/d", b"y")]


def test_restore_roundtrips_snapshot(fake_pasteboard):
    """快照 → 被覆盖 → 还原，数据必须一字不差地回来。"""
    snap = coords._snapshot_pasteboard()
    fake_pasteboard.clearContents()
    coords._restore_pasteboard(snap)

    assert len(fake_pasteboard.items) == 1
    got = fake_pasteboard.items[0]
    assert got.dataForType_("public.utf8-plain-text") == b"saved"


def test_restore_is_noop_when_snapshot_unavailable(fake_pasteboard):
    """拿不到快照时宁可留下粘贴文本，也不能用空内容覆盖用户的剪贴板。"""
    fake_pasteboard.items = [_FakePBItem({"a/b": b"keep"})]
    coords._restore_pasteboard(None)
    assert fake_pasteboard.written == []
    assert fake_pasteboard.items[0].dataForType_("a/b") == b"keep"