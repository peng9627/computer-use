"""AX 树节点 ``set_value`` 能力的探测单测。

``set_value`` 不是 AX 动作名，光查 ``AXUIElementCopyActionNames`` 永远报不出来。
但树里不报它，模型就会放弃赋值、改走「focus + 按键」——而按键要求前台，
还会被 `type_text` 的落点校验拦住。两边的代价差一个数量级，必须探。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from computer_use.ax import provider  # noqa: E402
from computer_use.types import Role  # noqa: E402


class _FakeEl:
    def __init__(self, **attrs) -> None:
        self.attrs = attrs


def _builder(monkeypatch, *, settable: bool):
    monkeypatch.setattr(provider, "get_attr", lambda el, attr: el.attrs.get(attr))
    # 离线替身不是真的 AXUIElement，批量读必然不可用
    monkeypatch.setattr(provider, "get_attrs", lambda el, attrs: None)
    monkeypatch.setattr(provider._Builder, "_read_bounds", lambda self, el: None)
    monkeypatch.setattr(
        provider, "actions_of", lambda el: tuple(el.attrs.get("AXActionNames") or ())
    )
    monkeypatch.setattr(provider, "value_settable", lambda el: settable)
    return provider._Builder()


def _build(monkeypatch, el, *, settable: bool):
    return _builder(monkeypatch, settable=settable).build_full(el)


def test_settable_text_field_reports_set_value(monkeypatch):
    el = _FakeEl(AXRole="AXTextField", AXTitle="搜索")
    node = _build(monkeypatch, el, settable=True)
    assert node.role is Role.TEXT_FIELD
    assert "set_value" in node.actions


def test_readonly_text_field_does_not_report_set_value(monkeypatch):
    """可写性就是判据：报了但不能写，模型会照着树发请求然后失败。"""
    el = _FakeEl(AXRole="AXTextField", AXTitle="搜索")
    node = _build(monkeypatch, el, settable=False)
    assert "set_value" not in node.actions


def test_secure_text_field_never_reports_set_value(monkeypatch):
    """密码框能写也不报：与快照侧不读值的理由一致，它不该被程序化填值。"""
    el = _FakeEl(AXRole="AXSecureTextField", AXTitle="密码", AXActionNames=["AXConfirm"])
    node = _build(monkeypatch, el, settable=True)
    assert node.password is True
    assert "set_value" not in node.actions


def test_secure_subrole_survives_selection_without_value(monkeypatch):
    el = _FakeEl(AXRole="AXTextField", AXSubrole="AXSecureTextField", AXValue="不可读")
    builder = _builder(monkeypatch, settable=True)
    node, = builder.select(builder.build_full(el))
    assert node.password and node.real_role == "AXTextField" and node.subrole == "AXSecureTextField"
    assert node.value is None and "value" not in node.to_dict() and "set_value" not in node.actions


def test_button_is_not_probed_for_set_value(monkeypatch):
    """按钮的 AXValue 不是可写文本，探它只是白花一次 IPC。"""
    probed = []
    monkeypatch.setattr(provider, "value_settable", lambda el: probed.append(el) or True)
    b = _builder(monkeypatch, settable=True)
    node = b.build_full(_FakeEl(AXRole="AXButton", AXActionNames=["AXPress"]))
    assert probed == []
    assert node.actions == ("press",)


def test_set_value_alone_makes_node_has_action(monkeypatch):
    """有的自绘输入框一个 AX 动作都没有，但能赋值。"""
    el = _FakeEl(AXRole="AXTextArea", AXTitle="正文")
    node = _build(monkeypatch, el, settable=True)
    assert node.has_action is True


def test_set_value_is_emitted_to_tool_surface(monkeypatch):
    b = _builder(monkeypatch, settable=True)
    node = b.build_full(_FakeEl(AXRole="AXTextField", AXTitle="搜索"))
    roots = b.select(node)
    assert roots[0].to_dict()["actions"] == ["press", "set_value"] or (
        roots[0].to_dict()["actions"] == ["set_value"]
    )


def test_value_settable_returns_false_without_platform(monkeypatch):
    """Windows 上 ``_AS()`` 会抛；探测不能把整次采集带崩。"""

    def boom():
        raise RuntimeError("no ApplicationServices")

    monkeypatch.setattr(provider, "_AS", boom)
    assert provider.value_settable(object()) is False


def test_value_settable_reads_settable_flag(monkeypatch):
    class _AS:
        def AXUIElementIsAttributeSettable(self, el, attr, out):
            return 0, True

    monkeypatch.setattr(provider, "_AS", lambda: _AS())
    assert provider.value_settable(object()) is True

    class _AS2:
        def AXUIElementIsAttributeSettable(self, el, attr, out):
            return 0, False

    monkeypatch.setattr(provider, "_AS", lambda: _AS2())
    assert provider.value_settable(object()) is False

    class _AS3:
        def AXUIElementIsAttributeSettable(self, el, attr, out):
            raise TypeError("not an AXUIElement")

    monkeypatch.setattr(provider, "_AS", lambda: _AS3())
    assert provider.value_settable(object()) is False
