"""AXObserver 增量订阅的离线单测。

真机验证（Chrome 窗口 resize → ``AXWindowResized``）不在单测覆盖范围，
这里只锁行为契约：超时语义、跳过不支持的订阅、生命周期、便捷入口报错。

两个必须 mock 的点：
* ``Observer._wrap_callback`` —— 真机上它需要一次 ``objc.callbackFor``，
  在无权限环境会连带失败，这里换成恒等函数。
* ``ApplicationServices.AXObserverCreate`` / ``AXObserverAddNotification``
  —— 不碰真进程。
"""

from __future__ import annotations

import pytest

from say_pilot import ax as ax_pkg
from say_pilot.ax import observer as obs_mod
from say_pilot.ax import provider as prov_mod
from say_pilot.ax.observer import NOTIFICATIONS, Change, Observer, wait_change
from say_pilot.types import SayPilotError, ErrorCode


class _FakeAS:
    """最小 ApplicationServices 替身。"""

    def __init__(self, create_err=0, add_returns=None):
        self.create_err = create_err
        self.add_returns = add_returns or {}
        self.added: list[tuple[object, str]] = []
        #: 记录 AXUIElementSetMessagingTimeout 的调用，验证「订阅阶段也有超时上限」
        self.messaging_timeouts: list[tuple[object, float]] = []

    def AXObserverCreate(self, pid, cb, ctx):  # noqa: N802 - 模仿 C API
        return self.create_err, (object() if self.create_err == 0 else None)

    def AXObserverAddNotification(self, observer, element, name, info):  # noqa: N802
        self.added.append((element, name))
        return self.add_returns.get(name, 0)

    def AXUIElementCreateApplication(self, pid):  # noqa: N802
        return ("app", pid)

    def AXUIElementSetMessagingTimeout(self, el, seconds):  # noqa: N802
        self.messaging_timeouts.append((el, seconds))
        return 0

    def AXObserverGetRunLoopSource(self, observer):  # noqa: N802
        return "source"


class _FakeCF:
    kCFRunLoopDefaultMode = "kCFRunLoopDefaultMode"

    def CFRunLoopGetCurrent(self):  # noqa: N802
        return "loop"

    def CFRunLoopAddSource(self, loop, source, mode):  # noqa: N802
        return None

    def CFRunLoopRemoveSource(self, loop, source, mode):  # noqa: N802
        return None

    def CFRunLoopRunInMode(self, mode, timeout, return_after):  # noqa: N802
        return 0


@pytest.fixture
def fake_env(monkeypatch):
    """装好 AS/CF/回调包装三个替身，返回 (AS, CF)。"""
    fake_as = _FakeAS()
    fake_cf = _FakeCF()
    monkeypatch.setattr(obs_mod, "_AS", lambda: fake_as)
    monkeypatch.setattr(obs_mod, "_CF", lambda: fake_cf)
    monkeypatch.setattr(obs_mod, "_wrap_callback", lambda fn: (fn, None))
    # ``add_app`` 走 ``provider.app_element()``（为了拿到消息超时），
    # 所以 provider 的 ``_AS`` 也必须指向同一个替身。
    monkeypatch.setattr(prov_mod, "_AS", lambda: fake_as)
    return fake_as, fake_cf


# --------------------------------------------------------------------------
# 常量与数据结构
# --------------------------------------------------------------------------


def test_notifications_are_ax_strings():
    assert NOTIFICATIONS, "通知列表不能为空"
    for n in NOTIFICATIONS:
        assert isinstance(n, str) and n.startswith("AX")


def test_change_to_dict_rounds_time():
    c = Change(notification="AXTitleChanged", element="el", at=12.34567)
    d = c.to_dict()
    assert d["notification"] == "AXTitleChanged"
    assert d["at"] == 12.346
    assert set(d) == {"notification", "element", "at"}


def test_change_to_dict_without_element():
    assert Change(notification="AXLayoutChanged").to_dict()["element"] is None


def test_package_exports():
    for name in ("Observer", "Change", "NOTIFICATIONS", "wait_change"):
        assert hasattr(ax_pkg, name)
        assert name in ax_pkg.__all__


# --------------------------------------------------------------------------
# 构造
# --------------------------------------------------------------------------


def test_create_failure_raises_internal(monkeypatch):
    fake_as = _FakeAS(create_err=-25204)
    monkeypatch.setattr(obs_mod, "_AS", lambda: fake_as)
    monkeypatch.setattr(obs_mod, "_wrap_callback", lambda fn: (fn, None))
    with pytest.raises(SayPilotError) as ei:
        Observer(1234)
    assert ei.value.code is ErrorCode.INTERNAL
    assert "-25204" in ei.value.message


# --------------------------------------------------------------------------
# 订阅
# --------------------------------------------------------------------------


def test_add_counts_registered(fake_env):
    fake_as, _ = fake_env
    ob = Observer(999)
    assert ob.add("win", ("AXTitleChanged", "AXValueChanged")) == 2
    assert len(fake_as.added) == 2


def test_add_skips_unsupported(fake_env):
    """-25205 kAXErrorNotificationUnsupported 应被跳过而非抛错。"""
    fake_as, _ = fake_env
    fake_as.add_returns = {"AXLayoutChanged": -25205}
    ob = Observer(999)
    ok = ob.add("win", ("AXTitleChanged", "AXLayoutChanged"))
    assert ok == 1
    assert len(fake_as.added) == 2  # 两条都尝试过


def test_add_swallows_exception(fake_env, monkeypatch):
    fake_as, _ = fake_env

    def boom(*a):
        raise RuntimeError("bad element")

    monkeypatch.setattr(fake_as, "AXObserverAddNotification", boom)
    assert Observer(999).add("win", ("AXTitleChanged",)) == 0


def test_add_app_uses_application_element(fake_env):
    fake_as, _ = fake_env
    ob = Observer(4242)
    assert ob.add_app() == len(NOTIFICATIONS)
    assert fake_as.added[0][0] == ("app", 4242)


def test_add_app_sets_messaging_timeout(fake_env):
    """订阅阶段同样会发 IPC：卡死应用必须在这个阶段就有上限。

    ``wait_change`` 的 ``timeout`` 只约束事件循环，约束不了「登记订阅」这一次调用。
    """
    fake_as, _ = fake_env
    Observer(4242).add_app()
    assert fake_as.messaging_timeouts == [(
        ("app", 4242), prov_mod.AX_MESSAGING_TIMEOUT_SEC
    )]


def test_add_keeps_element_reference(fake_env):
    """元素引用必须保活，否则 C 层回调拿到的是悬空指针。"""
    ob = Observer(999)
    el = object()
    ob.add(el)
    assert el in ob._refs


# --------------------------------------------------------------------------
# 等待
# --------------------------------------------------------------------------


def test_run_times_out_without_events(fake_env):
    ob = Observer(999)
    events, timed_out = ob.run(0.01)
    assert events == [] and timed_out is True


def test_run_aborts_without_waiting_for_timeout(fake_env):
    ob = Observer(999)
    events, timed_out = ob.run(30.0, abort_check=lambda: True)
    assert events == [] and timed_out is False


def test_run_returns_preset_events(fake_env):
    ob = Observer(999)
    ob._events.append(Change(notification="AXValueChanged"))
    events, timed_out = ob.run(3.0)
    assert timed_out is False
    assert [e.notification for e in events] == ["AXValueChanged"]


def test_run_does_not_drain(fake_env):
    """run() 返回副本，事件仍留在队列里，由调用方显式 drain。"""
    ob = Observer(999)
    ob._events.append(Change(notification="AXTitleChanged"))
    ob.run(1.0)
    assert ob.drain()


def test_drain_clears(fake_env):
    ob = Observer(999)
    ob._events.extend([Change(notification="AXValueChanged"), Change(notification="AXLayoutChanged")])
    got = ob.drain()
    assert len(got) == 2
    assert ob.drain() == []


def test_run_without_observer_raises(fake_env):
    ob = Observer(999)
    ob.close()
    with pytest.raises(SayPilotError) as ei:
        ob.run(0.01)
    assert ei.value.code is ErrorCode.INTERNAL


# --------------------------------------------------------------------------
# 便捷入口与生命周期
# --------------------------------------------------------------------------


def test_wait_change_raises_when_nothing_registered(fake_env):
    fake_as, _ = fake_env
    fake_as.add_returns = {n: -25205 for n in NOTIFICATIONS}
    with pytest.raises(SayPilotError) as ei:
        wait_change(999, element="win", timeout=0.01)
    assert ei.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_wait_change_returns_dict(fake_env):
    out = wait_change(999, element="win", timeout=0.01)
    assert out["pid"] == 999
    assert out["registered"] > 0
    assert out["timed_out"] is True
    assert out["count"] == 0
    assert out["changes"] == []


def test_wait_change_without_element_subscribes_app(fake_env):
    fake_as, _ = fake_env
    wait_change(777, timeout=0.01)
    assert fake_as.added[0][0] == ("app", 777)


def test_close_releases_refs(fake_env):
    ob = Observer(999)
    ob.add("win")
    ob.close()
    assert ob._refs == []
    assert ob._observer is None


def test_context_manager_closes(fake_env):
    with Observer(999) as ob:
        ob.add("win")
    assert ob._refs == []
