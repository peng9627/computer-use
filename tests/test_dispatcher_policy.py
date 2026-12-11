"""dispatcher 的新增能力单测：危险清单可配置、界面变化校验接线、跨屏校验。

这里只测「接线是否正确」：真实的截图、真实的事件注入都在真机上验。
"""

from __future__ import annotations

import pytest

from computer_use import dispatcher as disp_mod
from computer_use.policy import RiskyRules, load_rules
from computer_use.types import ActionResult, ComputerUseError, ErrorCode, Point, Rect, Role, Target, WindowInfo


class _Resolver:
    def __init__(self, target):
        self._t = target

    def resolve(self, pid, window_id, element_id):
        return self._t


def _coord_target(label="OK", bounds=Rect(100, 100, 80, 40)) -> Target:
    return Target(kind="coord", element_id="v1", role=Role.BUTTON, label=label,
                  bounds=bounds, channel="vision", confidence=0.9)


def _ax_target(label="OK") -> Target:
    return Target(kind="ax", element_id="e0", role=Role.BUTTON, label=label,
                  bounds=Rect(100, 100, 80, 40))


WIN = WindowInfo(7, 42, "App", "t", Rect(0, 0, 800, 600))


@pytest.fixture
def patched(monkeypatch):
    """替换窗口查询、显示器查询、坐标执行与校验，全部可控。"""
    import computer_use.vision.coords as coords
    import computer_use.vision.diff as diff
    import computer_use.screens as screens

    monkeypatch.setattr(disp_mod.win_mod, "get_window", lambda wid: WIN)
    # 前台校验直接放行：这里测的是策略与校验接线，前台判定在 test_dispatcher 里已覆盖
    monkeypatch.setattr(disp_mod.Dispatcher, "_assert_front", lambda self, wid: None)
    calls = {"exec": [], "diff": []}

    # AX 侧：不给真元素，直接固定返回成功/失败，避免碰到真 AX IPC
    import computer_use.ax.actions as ax_actions

    def fake_ax_execute(target, action, value):
        return ActionResult(ok=True, element_id=target.element_id, action=action, channel="ax")

    monkeypatch.setattr(ax_actions, "execute", fake_ax_execute)

    def fake_execute(target, action, value, point, **kw):
        calls["exec"].append((action, value, point))
        return ActionResult(ok=True, element_id=target.element_id, action=action, channel="vision")

    monkeypatch.setattr(coords, "execute", fake_execute)
    monkeypatch.setattr(screens, "display_at", lambda p, ds=None: _FakeDisplay())

    class _D:
        changed = True
        unknown = False
        ratio = 0.5

        def to_dict(self):
            return {"changed": True, "change_ratio": 0.5}

    monkeypatch.setattr(diff, "take_before", lambda wid, size=None: (__import__("pathlib").Path("/tmp/x.png"), [1]))
    monkeypatch.setattr(diff, "cleanup", lambda b: None)

    def fake_diff(wid, settle_sec=0.0, before=None, **kw):
        calls["diff"].append(wid)
        assert before is not None, "基线图必须在动作前拍好"
        return _D()

    monkeypatch.setattr(diff, "diff_window", fake_diff)
    return calls


class _FakeDisplay:
    display_id = 1
    scale = 2.0


def _dispatch(target, action="click", value=None, allow_risky=False, verify=False,
              rules=None, quiet=False):
    """默认 quiet=False：这一组测的是策略/校验接线，不是安静模式闸门。

    安静模式有自己的专门用例（test_quiet_*），默认关掉避免每一条都被闸门挡住。
    """
    d = disp_mod.Dispatcher(_Resolver(target), rules=rules)
    return d.dispatch(target, 42, 7, action, value, allow_risky, verify, quiet)


# --------------------------------------------------------------------------
# 危险动作清单
# --------------------------------------------------------------------------


def test_custom_rule_blocks_label(patched):
    rules = load_rules(paths=[], explicit={"words": ["send-email-now"]})
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_coord_target("Send-Email-Now"), rules=rules)
    assert ei.value.code == ErrorCode.RISKY_BLOCKED
    # 错误里必须指出命中的是哪条规则，否则用户无法判断是配置问题还是真危险
    assert "send" in ei.value.message


def test_allow_whitelist_overrides_rule(patched):
    rules = load_rules(paths=[], explicit={"allow": ["取消删除"]})
    res = _dispatch(_coord_target("取消删除"), rules=rules)
    assert res.ok


def test_allow_risky_flag_still_works(patched):
    res = _dispatch(_coord_target("Delete all"), allow_risky=True)
    assert res.ok


def test_safe_label_passes(patched):
    assert _dispatch(_coord_target("Search")).ok


def test_word_boundary_prevents_false_positive(patched):
    """`sender` 里含 `send`，但绝不能拦。"""
    assert _dispatch(_coord_target("Sender address")).ok


def test_dispatcher_defaults_to_process_rules():
    d = disp_mod.Dispatcher(_Resolver(_coord_target()))
    assert d.rules is None  # 惰性：真正判定时才取进程级规则


# --------------------------------------------------------------------------
# 界面变化校验
# --------------------------------------------------------------------------


def test_verify_off_by_default(patched):
    _dispatch(_coord_target())
    assert patched["diff"] == []


def test_verify_takes_baseline_before_action(patched):
    res = _dispatch(_coord_target(), verify=True)
    assert len(patched["exec"]) == 1
    assert patched["diff"] == [7]
    assert res.change["changed"] is True


def test_verify_marks_suspect_when_no_change(patched, monkeypatch):
    import computer_use.vision.diff as diff

    class _D:
        changed = False
        unknown = False
        ratio = 0.0

        def to_dict(self):
            return {"changed": False, "change_ratio": 0.0}

    monkeypatch.setattr(diff, "diff_window", lambda *a, **kw: _D())
    res = _dispatch(_coord_target(), verify=True)
    # 不抛错：动作发出去过，抛错会诱发重复点击
    assert res.ok
    assert res.change["suspect"] == "no_visible_change"


def test_verify_does_not_mark_suspect_when_unknown(patched, monkeypatch):
    """截图失败 ≠ 没变化，不能提示调用方重试。"""
    import computer_use.vision.diff as diff

    class _D:
        changed = False
        unknown = True
        ratio = 0.0

        def to_dict(self):
            return {"changed": False, "unknown": True}

    monkeypatch.setattr(diff, "diff_window", lambda *a, **kw: _D())
    res = _dispatch(_coord_target(), verify=True)
    assert "suspect" not in res.change


def test_change_field_serialized_in_result(patched):
    res = _dispatch(_coord_target(), verify=True)
    d = res.to_dict()
    assert "change" in d and d["change"]["changed"] is True


def test_no_change_field_when_not_verified(patched):
    res = _dispatch(_coord_target())
    assert "change" not in res.to_dict()


@pytest.mark.parametrize("action", ["type_text", "key_press"])
def test_verify_is_honored_for_keyboard_actions(patched, action):
    """键盘动作早期直接 return，会把 verify 悄悄丢掉，change 恒为 None。

    真机上就是这样：调用方传 verify=true 拿不到任何校验结果，
    只能靠人工看屏幕发现「什么都没发生」。这里锁死这条路径。
    """
    res = _dispatch(_coord_target(), action=action, value="x", verify=True)
    assert res.ok
    assert patched["diff"] == [7], "键盘动作也必须做前后比对"
    assert res.change is not None and res.change["changed"] is True


def test_keyboard_actions_do_not_inject_at_element_center(patched):
    """type_text / key_press 走剪贴板与键盘事件，不该再把点算成元素中心。

    目标点只用于「落点是否在窗口/屏幕内」的校验，这里确认它没有传给执行层。
    """
    _dispatch(_coord_target(bounds=Rect(500, 500, 80, 40)), action="type_text", value="x")
    action, value, point = patched["exec"][-1]
    assert action == "type_text" and value == "x"
    assert point == Point(0, 0)


# --------------------------------------------------------------------------
# 跨屏：目标点必须落在某块真实显示器上
# --------------------------------------------------------------------------


def test_point_outside_all_displays_is_rejected(patched, monkeypatch):
    """副屏斜挂时屏幕间有空隙，点进去必须报错而不是被事件系统静默丢弃。"""
    import computer_use.screens as screens

    def boom(p, ds=None):
        raise ComputerUseError(ErrorCode.OUT_OF_BOUNDS, "不在任何显示器范围内", "布局：...")

    monkeypatch.setattr(screens, "display_at", boom)
    with pytest.raises(ComputerUseError) as ei:
        _dispatch(_coord_target())
    assert ei.value.code == ErrorCode.OUT_OF_BOUNDS
    assert "显示器" in ei.value.message


def test_semantic_action_does_not_check_displays(patched, monkeypatch):
    """语义动作不产生坐标事件，不该被多屏校验拖住。

    即使显示器枚举直接抛错，AX 语义动作也必须正常返回。
    """
    import computer_use.screens as screens

    def boom(p, ds=None):
        raise AssertionError("语义动作不应检查显示器")

    monkeypatch.setattr(screens, "display_at", boom)
    res = _dispatch(_ax_target(), action="press")
    # 走的是 AX 侧，根本没进坐标分支
    assert res.ok and not res.degraded
