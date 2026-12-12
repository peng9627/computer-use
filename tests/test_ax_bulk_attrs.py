"""AX 批量读属性（``get_attrs``）与 ``has_action`` 判定的单测。

这两条都属于「属性名写错不会报错、只是永远返回空」的静默失败类型，
真机上表现为「按钮凭空消失」，离线必须用替身钉住。
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use.ax import provider  # noqa: E402
from computer_use.types import ComputerUseError, ErrorCode  # noqa: E402


class _FakeAXValue:
    """模拟 pyobjc 的 AXValue 包装（``AXValueGetValue`` 的目标）。"""

    def __init__(self, kind, payload) -> None:
        self.kind = kind
        self.payload = payload


class _FakeAS:
    """只实现 ``get_attrs`` 用到的三个符号。"""

    kAXValueAXErrorType = "err"

    def __init__(self, *, result=None, code=0, values=None) -> None:
        self.result = result
        self.code = code
        self.values = values
        self.calls = []

    def AXUIElementCopyMultipleAttributeValues(self, el, names, options, out):
        self.calls.append(list(names))
        if isinstance(self.result, Exception):
            raise self.result
        return self.code, self.values

    def AXValueGetValue(self, value, kind, out):
        if isinstance(value, _FakeAXValue) and value.kind == kind:
            return True, value.payload
        return False, None


def _patch_as(monkeypatch, fake):
    monkeypatch.setattr(provider, "_AS", lambda: fake)


def test_get_attrs_returns_dict_in_requested_order(monkeypatch):
    fake = _FakeAS(values=["AXButton", 1, "确定"])
    _patch_as(monkeypatch, fake)
    got = provider.get_attrs(object(), ["AXRole", "AXEnabled", "AXTitle"])
    assert got == {"AXRole": "AXButton", "AXEnabled": 1, "AXTitle": "确定"}


def test_get_attrs_normalizes_axerror_sentinel_to_none(monkeypatch):
    """属性不存在时返回的是包着 AXError 的 AXValue，不是 None。

    直接当真实值用会让 ``str(v)`` 产出 ``<AXValue 0x...> {value = error:...}``，
    这串垃圾会一路进到模型上下文。
    """
    fake = _FakeAS(
        values=[
            "AXButton",
            _FakeAXValue("err", -25205),  # kAXErrorAttributeUnsupported
            _FakeAXValue("err", -25212),  # kAXErrorIllegalArgument
            "确定",
        ]
    )
    _patch_as(monkeypatch, fake)
    got = provider.get_attrs(object(), ["AXRole", "AXSubrole", "AXValue", "AXTitle"])
    assert got == {"AXRole": "AXButton", "AXSubrole": None, "AXValue": None, "AXTitle": "确定"}


def test_get_attrs_keeps_non_error_axvalue(monkeypatch):
    """AXPosition/AXSize 是真正的 AXValue，不能被当成错误抹掉。"""

    class _OnlyError(_FakeAS):
        def AXValueGetValue(self, value, kind, out):
            return False, None  # 不是 AXError 类型

    pos = _FakeAXValue("point", (1, 2))
    _patch_as(monkeypatch, _OnlyError(values=[pos]))
    got = provider.get_attrs(object(), ["AXPosition"])
    assert got == {"AXPosition": pos}


def test_get_attrs_returns_none_when_count_mismatches(monkeypatch):
    """返回值个数对不上就整批作废：错位的字典比慢更糟。"""
    _patch_as(monkeypatch, _FakeAS(values=["AXButton"]))
    assert provider.get_attrs(object(), ["AXRole", "AXTitle"]) is None


def test_get_attrs_returns_none_on_error_code(monkeypatch):
    _patch_as(monkeypatch, _FakeAS(code=-25201, values=None))
    assert provider.get_attrs(object(), ["AXRole"]) is None


def test_get_attrs_returns_none_on_exception(monkeypatch):
    """非 AXUIElement / 无权限时不能抛，调用方据此退回逐属性读。"""
    _patch_as(monkeypatch, _FakeAS(result=TypeError("not an AXUIElement")))
    assert provider.get_attrs(object(), ["AXRole"]) is None


def test_get_attrs_returns_none_without_platform_support(monkeypatch):
    """Windows 上 ``_AS()`` 会抛 PLATFORM_UNSUPPORTED，必须退化成 None。"""

    def boom():
        raise RuntimeError("no ApplicationServices")

    monkeypatch.setattr(provider, "_AS", boom)
    assert provider.get_attrs(object(), ["AXRole"]) is None


# ---------------------------------------------------------------------------
# _Builder：批量预取与 has_action
# ---------------------------------------------------------------------------


class _FakeEl:
    def __init__(self, **attrs) -> None:
        self.attrs = attrs


def _builder(monkeypatch, *, bulk: bool):
    """构造一个 _Builder，属性来源可控：bulk=True 走批量预取，False 只走逐属性。"""
    calls = []

    def fake_get_attr(el, attr):
        calls.append(("single", attr))
        return el.attrs.get(attr)

    def fake_get_attrs(el, attrs):
        calls.append(("bulk", tuple(attrs)))
        if not bulk:
            return None
        return {a: el.attrs.get(a) for a in attrs}

    monkeypatch.setattr(provider, "get_attr", fake_get_attr)
    monkeypatch.setattr(provider, "get_attrs", fake_get_attrs)
    monkeypatch.setattr(provider, "actions_of", lambda el: tuple(el.attrs.get("actions") or ()))
    monkeypatch.setattr(provider._Builder, "_read_bounds", lambda self, el: None)
    return provider._Builder(), calls


def test_bulk_prefetch_replaces_per_attribute_reads(monkeypatch):
    """批量可用时，10 个属性只该付一次 IPC（外加动作查询）。"""
    b, calls = _builder(monkeypatch, bulk=True)
    b.build_full(_FakeEl(AXRole="AXButton", AXTitle="确定"))
    single = [c for c in calls if c[0] == "single"]
    assert len(single) <= 1, f"批量可用时不该逐属性读：{single}"


def test_bulk_prefetch_falls_back_to_single(monkeypatch):
    """批量通道不可用（老系统 / 非 AXUIElement）时必须静默退回逐属性读。"""
    b, calls = _builder(monkeypatch, bulk=False)
    node = b.build_full(_FakeEl(AXRole="AXButton", AXTitle="确定"))
    assert node.label == "确定"
    assert node.real_role == "AXButton"
    attrs = {c[1] for c in calls if c[0] == "single"}
    assert {"AXRole", "AXTitle"} <= attrs


def test_has_action_uses_action_names_query_not_attribute(monkeypatch):
    """``AXActionNames`` 作为属性读**恒失败**（真机实测 -25205）。

    判 has_action 必须走 AXUIElementCopyActionNames，否则无名按钮全部消失：
    实测计算器窗口 22 个按钮里 3 个标题栏按钮没有 title，只能靠 has_action 存活。
    """
    b, _ = _builder(monkeypatch, bulk=False)
    el = _FakeEl(AXRole="AXButton", actions=["AXPress"])
    node = b.build_full(el)
    assert node.has_action is True


def test_no_action_for_static_roles_skips_ipc(monkeypatch):
    """纯文本/静态角色不查动作列表，一次 IPC 都不该付。"""
    b, calls = _builder(monkeypatch, bulk=False)
    touched = []
    monkeypatch.setattr(provider, "actions_of", lambda el: touched.append(el) or ())

    node = b.build_full(_FakeEl(AXRole="AXStaticText", AXValue="hello"))
    assert node.has_action is False
    assert touched == []


def test_actions_of_degrades_when_ax_unavailable(monkeypatch):
    """动作探测属于附赠信息：拿不到 AX 框架时返回空，不能让整次采集炸掉。

    ``build_full`` 现在每个节点都查一次动作列表，所以 ``actions_of`` 一旦
    把「没有 ApplicationServices」抛出去，取树在非 macOS 上就全挂。
    与 ``value_settable`` 同一条契约：能力缺失只降级，不阻断采集。
    """

    def no_framework():
        raise ComputerUseError(ErrorCode.PLATFORM_UNSUPPORTED, "没有 AX")

    monkeypatch.setattr(provider, "_AS", no_framework)
    assert provider.actions_of(object()) == ()

    # 让 build_full 走完整条路径：动作查不到也必须返回节点，而不是抛
    b, _ = _builder(monkeypatch, bulk=False)
    node = b.build_full(_FakeEl(AXRole="AXButton", AXTitle="确定"))
    assert node.label == "确定"
    assert node.has_action is False


def test_unnamed_title_bar_button_survives_with_action(monkeypatch):
    """回归：标题栏的关闭/最小化/全屏按钮没有 title，只靠动作存活。"""
    b, _ = _builder(monkeypatch, bulk=False)
    node = b.build_full(_FakeEl(AXRole="AXButton", actions=["AXPress"]))
    out = b.select(node)
    assert [n.label for n in out] == ["AXButton"]
