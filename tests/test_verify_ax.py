"""`verify` 在各通道上的一致性：传了就必须真的校验，不能静默丢弃。

历史缺陷：AX 语义动作成功后直接 `return res`，`verify=true` 拿到的
`change` 是 `None`。调用方无法区分「校验了、界面没动」与「压根没校验」，
于是把「AX 写入成功但界面未重绘」误判成失败，或反过来放过了真失败。
"""

from __future__ import annotations

import pytest

from computer_use import dispatcher as disp_mod
from computer_use.dispatcher import Dispatcher
from computer_use.types import ActionResult, Rect, Role, Target, WindowInfo

WIN = WindowInfo(7, 42, "App", "t", Rect(0, 0, 800, 600))


class _Resolver:
    def __init__(self, target):
        self._t = target

    def resolve(self, pid, window_id, element_id):
        return self._t


def _ax_target() -> Target:
    return Target(kind="ax", element_id="e0", role=Role.BUTTON, label="OK",
                  bounds=Rect(100, 100, 80, 40))


def _coord_target() -> Target:
    return Target(kind="coord", element_id="v1", role=Role.BUTTON, label="OK",
                  bounds=Rect(100, 100, 80, 40), channel="vision", confidence=0.9)


@pytest.fixture
def world(monkeypatch):
    """全部外部依赖替换掉；diff 用一个可观测的假结果。"""
    import computer_use.ax.actions as ax_actions
    import computer_use.screens as screens
    import computer_use.vision.coords as coords
    import computer_use.vision.diff as diff

    class _Diff:
        def __init__(self, changed, unknown=False):
            self.changed = changed
            self.unknown = unknown

        def to_dict(self):
            d = {"changed": self.changed, "change_ratio": 0.5 if self.changed else 0.0,
                 "sample": 48, "capture_ms": 10.0}
            if self.unknown:
                d["unknown"] = True
            return d

    seen = {"take": [], "cleanup": [], "diff": []}

    def take_before(wid, size=None):
        seen["take"].append(wid)
        return ("/tmp/fake-baseline.tiff", [0] * 10)

    def cleanup(before):
        seen["cleanup"].append(before)

    def diff_window(wid, before=None):
        seen["diff"].append(wid)
        return _Diff(changed=True)

    monkeypatch.setattr(diff, "take_before", take_before)
    monkeypatch.setattr(diff, "cleanup", cleanup)
    monkeypatch.setattr(diff, "diff_window", diff_window)
    monkeypatch.setattr(disp_mod.win_mod, "get_window", lambda wid: WIN)
    monkeypatch.setattr(disp_mod.win_mod, "is_front_window", lambda wid: True)
    monkeypatch.setattr(screens, "display_at",
                        lambda p, ds=None: type("D", (), {"display_id": 1, "scale": 2.0})())
    monkeypatch.setattr(ax_actions, "execute",
                        lambda t, a, v: ActionResult(ok=True, element_id=t.element_id,
                                                     action=a, channel="ax"))
    monkeypatch.setattr(coords, "execute",
                        lambda t, a, v, p, **kw: ActionResult(ok=True, element_id=t.element_id,
                                                             action=a, channel="vision",
                                                             injected_point=p))
    return seen


def _dispatch(target, action, *, verify, value=None):
    return Dispatcher(_Resolver(target)).dispatch(
        target, 42, 7, action, value, False, verify, True
    )


# --------------------------------------------------------------------------
# AX 语义动作
# --------------------------------------------------------------------------


def test_verify_works_on_ax_semantic_action(world):
    """AX 语义动作传 verify=true 时必须真的拍基准 + 比对。"""
    res = _dispatch(_ax_target(), "press", verify=True)
    assert res.ok and res.channel == "ax"
    assert world["take"] == [7], "AX 路径没有拍基准图"
    assert world["diff"] == [7], "AX 路径没有做比对"
    assert res.change is not None, "AX 路径把 verify 静默丢了"
    assert res.change["changed"] is True


def test_verify_false_does_not_touch_screenshots(world):
    """没传 verify 时一帧都不该截（截图有成本）。"""
    _dispatch(_ax_target(), "press", verify=False)
    assert world["take"] == []
    assert world["diff"] == []


def test_ax_result_reports_no_change_suspect(world, monkeypatch):
    """AX 写入后界面没动，要标注 suspect，而不是让调用方以为成功。"""
    import computer_use.vision.diff as diff

    class _D:
        changed = False
        unknown = False

        def to_dict(self):
            return {"changed": False, "change_ratio": 0.0, "sample": 48, "capture_ms": 5.0}

    monkeypatch.setattr(diff, "diff_window", lambda wid, before=None: _D())
    res = _dispatch(_ax_target(), "set_value", verify=True, value="x")
    assert res.change is not None
    assert res.change["suspect"] == "no_visible_change"


def test_ax_screenshot_failure_is_unknown_not_no_change(world, monkeypatch):
    """截图失败必须标 unknown，不能伪装成「界面没变」。"""
    import computer_use.vision.diff as diff

    class _D:
        changed = False
        unknown = True

        def to_dict(self):
            return {"changed": False, "change_ratio": 0.0, "sample": 48,
                    "capture_ms": 0.0, "unknown": True}

    monkeypatch.setattr(diff, "diff_window", lambda wid, before=None: _D())
    res = _dispatch(_ax_target(), "press", verify=True)
    assert res.change["unknown"] is True
    assert "suspect" not in res.change


# --------------------------------------------------------------------------
# 降级路径：基准图不能泄漏成孤儿文件
# --------------------------------------------------------------------------


def test_ax_failure_discards_baseline(world, monkeypatch):
    """AX 失败转坐标降级时，先前拍的基准图要清掉，不能留在 tmp 里。"""
    import computer_use.ax.actions as ax_actions

    monkeypatch.setattr(ax_actions, "execute",
                        lambda t, a, v: ActionResult(ok=False, element_id=t.element_id,
                                                     action=a, channel="ax"))
    res = _dispatch(_ax_target(), "press", verify=True)
    assert res.degraded is True
    # 降级后坐标路径会重新拍一张，所以 cleanup 至少发生过一次
    assert world["cleanup"], "降级路径没有清理之前的基准图"


def test_coord_path_still_verifies(world):
    """既有行为不能退化：坐标通道的 verify 照旧。"""
    res = _dispatch(_coord_target(), "click", verify=True)
    assert res.change is not None and res.change["changed"] is True
    assert world["take"] == [7]
