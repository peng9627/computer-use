"""节点复用、自动选路、局部截图和单次定位。所有外部界面都是替身。"""

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from computer_use import mcp_server as srv
from computer_use.ax import observer, provider
from computer_use.observation import Costs, image_tokens
from computer_use.query import filter_tree
from computer_use.types import (
    ActionResult, ComputerUseError, ErrorCode, Rect, Role, TreeNode, TreeSnapshot, WindowInfo,
)
from computer_use.vision import capture


WIN = WindowInfo(9, 7, "App", "窗口", Rect(-800, 40, 800, 600))


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    state = SimpleNamespace(
        win=WIN, reads=0, shots=[], closed=0, changed=False, notifications=8, truncated=False,
        nodes=[TreeNode("e0", Role.BUTTON, label="保存", bounds=Rect(-770, 60, 40, 20),
                        actions=("press",), real_role="AXButton")],
    )

    class Observer:
        def __init__(self, pid, names):
            assert "AXValueChanged" in names

        def add_app(self):
            return state.notifications

        def run(self, timeout):
            if state.changed:
                state.changed = False
                return [object()], False
            return [], True

        def close(self):
            state.closed += 1

    def snapshot(*args, **kwargs):
        state.reads += 1
        roots = [replace(n, element_id=f"e{i}") for i, n in enumerate(state.nodes)]
        return TreeSnapshot("ax", roots, node_count=len(roots), truncated=state.truncated), []

    def shoot(wid, out_dir, max_dimension=None, region=None):
        state.shots.append((region, max_dimension))
        area = capture.region_bounds(state.win.bounds, region) if region else state.win.bounds
        path = tmp_path / "win9_test.png"
        capture._pixel_bgra_to_png(20, 20, bytes(range(80)) * 20, path)
        return capture.Capture(path, state.win, int(area.width * 2), int(area.height * 2),
                               2, region=area if region else None)

    monkeypatch.delenv("COMPUTER_USE_IMAGE_TOKENS", raising=False)
    monkeypatch.delenv("COMPUTER_USE_MODEL_ROUND_MS", raising=False)
    monkeypatch.setattr(observer, "Observer", Observer)
    monkeypatch.setattr(srv.permissions, "require_accessibility", lambda: None)
    monkeypatch.setattr(srv.win_mod, "get_window", lambda wid: state.win)
    monkeypatch.setattr(srv.win_mod, "frontmost_window_of_pid", lambda pid: state.win)
    monkeypatch.setattr(srv.win_mod, "list_windows_by_pid", lambda pid: [state.win])
    monkeypatch.setattr(srv.screens, "describe_rect", lambda _: {})
    monkeypatch.setattr(provider, "snapshot", snapshot)
    monkeypatch.setattr(capture, "capture_window", shoot)
    state.cu = srv.ComputerUse(tmp_path)
    return state


def test_requery_reuses_ids_and_expires_on_notification_or_budget(desktop):
    cu = desktop.cu
    first = cu.observe(window_id=9, query="保存")
    assert first["cached"] is False and "e0 Button" in first["tree"]
    assert cu.observe(window_id=9, query="role=AXButton", compact=False)["roots"][0]["id"] == "e0"
    assert desktop.reads == 1 and desktop.shots == []
    desktop.changed = True
    second = cu.observe(window_id=9, query="保存")
    assert second["revision"] == first["revision"] + 1 and "e1 Button" in second["tree"]
    with pytest.raises(ComputerUseError) as exc:
        cu.resolver.resolve(7, 9, "e0")
    assert exc.value.code == ErrorCode.STALE_ELEMENT
    cu.observe(window_id=9, query="保存", max_nodes=8)
    cu.observe(window_id=9, query="保存", max_nodes=8, refresh=True)
    assert desktop.reads == 4
    cu._ax_cache._expires = time.monotonic() - 1
    assert not cu.observe(window_id=9, max_nodes=8)["cached"]
    assert desktop.closed == 4


def test_switching_window_session_and_geometry_cannot_alias(desktop):
    cu = desktop.cu
    cu.observe(window_id=9)
    desktop.win = replace(WIN, window_id=10)
    assert "e1 " in cu.observe(window_id=10)["tree"]
    assert cu._id_scope["e0"][0] == (7, 9) and cu._id_scope["e1"][0] == (7, 10)
    desktop.win = replace(desktop.win, bounds=Rect(0, 0, 400, 300))
    assert not cu.observe(window_id=10)["cached"]
    cu._session_key = "new"
    assert not cu.observe(window_id=10)["cached"]


def test_observer_unavailable_and_wait_change_invalidate(desktop, monkeypatch):
    cu = desktop.cu
    cu.observe(window_id=9)
    monkeypatch.setattr(observer, "wait_change", lambda *a, **kw: {"changes": ["AXTitleChanged"]})
    cu.wait_change(pid=7)
    desktop.notifications = 0
    assert not cu.observe(window_id=9)["cached"]
    assert not cu.observe(window_id=9)["cached"]
    assert desktop.reads == 3


def test_query_limit_counts_ancestors_and_redacts_password(desktop):
    root = TreeNode("e0", Role.WINDOW, children=[TreeNode(f"e{i}", Role.BUTTON, "a") for i in range(1, 6)])
    result = filter_tree([root], "a", limit=3)
    assert result.matched == 5 and result.truncated and result.returned == 3
    assert len(result.roots[0].children) == 2
    desktop.nodes = [TreeNode("e0", Role.TEXT_FIELD, label='名称\ne9 Button', value="不可见", password=True)]
    desktop.nodes += [TreeNode("e1", Role.TEXT, label="正文" * 5000)]
    out = desktop.cu.observe(window_id=9, for_action=False)
    assert out["channel"] == "ax" and "不可见" not in out["tree"] and "password" in out["tree"]
    assert len(out["tree"].splitlines()) == 2
    assert desktop.cu.observe(window_id=9, query="不可见")["query"]["matched"] == 0
    assert not desktop.shots


def test_reading_small_and_empty_trees_never_triggers_a_shot(desktop):
    cu = desktop.cu
    assert "保存" in cu.observe(pid=7)["tree"]
    assert not cu.observe(window_id=9, query="不存在")["tree"]
    desktop.nodes = []
    assert cu.observe(window_id=9, refresh=True)["reason"] == "AX_EMPTY"
    assert desktop.shots == []


def test_explicit_query_rejects_unknown_strategy_before_reading(desktop):
    with pytest.raises(ComputerUseError, match="strategy"):
        desktop.cu.observe(window_id=9, query="保存", strategy="unknown")
    assert desktop.reads == 0 and not desktop.shots


def test_cost_compares_remaining_time_and_extra_model_rounds(monkeypatch):
    cost = Costs(1800, 500, 0, 130, 0, 900)
    assert cost.prefer_image("balanced") and not cost.prefer_image("speed")
    assert not replace(cost, image_extra_calls=1).prefer_image("balanced")
    assert replace(cost, image_extra_calls=1, round_ms=30).prefer_image("balanced")
    assert replace(cost, tree_extra_calls=1).prefer_image("speed")
    assert replace(cost, tree_tokens=200, tree_ms=1600).prefer_image("speed")
    assert not replace(cost, tree_tokens=200).prefer_image("economy")
    monkeypatch.setenv("COMPUTER_USE_IMAGE_TOKENS", "400")
    assert image_tokens(WIN.bounds, 1280, False) == 580


def test_routing_uses_filtered_tree_then_estimate_and_latency(desktop):
    cu = desktop.cu
    desktop.nodes += [TreeNode("e1", Role.TEXT, label="正文" * 900, bounds=Rect(-780, 60, 40, 20))]
    region = [0, 0, 150, 100]
    assert cu.observe(window_id=9, query="保存", region=region)["channel"] == "ax"
    assert cu.observe(window_id=9, region=region, round_ms=900)["channel"] == "ax"
    assert cu.observe(window_id=9, region=region, strategy="tree")["channel"] == "ax"
    assert cu.observe(window_id=9, region=region, strategy="speed", for_action=False)["channel"] == "ax"
    out = cu.observe(window_id=9, region=region, for_action=False)
    assert out["channel"] == "vision" and out["estimate"]["image_extra_calls"] == 0
    assert desktop.shots == [(region, 1280)] and "tree" not in out
    cu._ax_cache.invalidate()
    cu._history.tree_ms = 2500
    cu._history.expires = time.monotonic() + 5
    assert cu.observe(window_id=9, region=region, strategy="speed")["channel"] == "vision"
    assert desktop.reads == 1
    assert cu.observe(window_id=9, region=region, refresh=True)["channel"] == "ax"
    assert desktop.reads == 2


def test_pending_ax_notification_blocks_skip_after_expiry(desktop):
    cu = desktop.cu
    region = [0, 0, 150, 100]
    cu.observe(window_id=9, region=region)
    cu._history.tree_ms = 2500
    cu._ax_cache._expires = time.monotonic() - 1
    desktop.changed = True
    desktop.nodes[0].label = "新标题"
    assert "新标题" in cu.observe(window_id=9, region=region, strategy="speed")["tree"]
    assert desktop.reads == 2 and not desktop.shots


def test_agent_budget_and_network_delay_change_observation(desktop):
    from computer_use.agent.llm import LLMConfig
    from computer_use.agent.loop import Agent

    desktop.nodes = [TreeNode("e0", Role.TEXT, label="a" * 2400)]
    agent = Agent(desktop.cu, SimpleNamespace(config=LLMConfig(vision=True)), max_result_chars=1800)
    args = {"window_id": 9, "strategy": "speed", "for_action": False}
    agent.round_ms = 25
    fast = agent._call_tool("get_ui_tree", args)
    assert fast["channel"] == "ax" and fast["estimate"]["tree_extra_calls"] == 1
    agent.round_ms = 1100
    slow = agent._call_tool("get_ui_tree", args)
    assert slow["channel"] == "vision" and slow["estimate"]["round_ms"] == 1100
    assert slow["estimate"]["image_tokens"] > slow["estimate"]["tree_tokens"]
    assert len(desktop.shots) == 1


def test_action_discards_region_estimate_before_next_observation(desktop, monkeypatch):
    cu = desktop.cu
    region = [0, 0, 150, 100]
    cu.observe(window_id=9, region=region)
    cu._history.tree_ms = 2500
    monkeypatch.setattr(cu.dispatcher, "act", lambda **kw: ActionResult(True, "e0", "press", "ax"))
    out = cu.act_sequence([{"element_id": "e0", "label": "旧调用的说明", "action": "press"}])
    assert out["ok"]
    desktop.nodes[0].password = True
    assert cu.observe(window_id=9, region=region, strategy="speed")["channel"] == "ax"
    assert desktop.reads == 2 and not desktop.shots


def test_automatic_image_failure_keeps_semantic_result(desktop, monkeypatch):
    desktop.nodes = [TreeNode("e0", Role.TEXT, label="内容" * 6000)]

    def deny(*args, **kwargs):
        raise ComputerUseError(ErrorCode.PERMISSION_DENIED, "无权限")

    monkeypatch.setattr(capture, "capture_window", deny)
    out = desktop.cu.observe(window_id=9)
    assert out["vision_error"] == str(ErrorCode.PERMISSION_DENIED) and out["tree"]
    with pytest.raises(ComputerUseError):
        desktop.cu.observe(window_id=9, force_vision=True)


def test_region_scopes_text_image_and_reuses_geometry(desktop):
    cu = desktop.cu
    region = [100, 140, 250, 160]
    assert cu.observe(window_id=9, region=region)["tree"] == ""
    out = cu.observe(window_id=9, force_vision=True, region=region)
    assert out["coordinate_system"]["image_bounds"]["x"] == -700
    params = dict(window_id=9, capture_id=out["capture_id"], pixel=True)
    with pytest.raises(ComputerUseError, match="capture_id"):
        cu.register_points(9, [{"x": 100, "y": 80}], pixel=True)
    with pytest.raises(ComputerUseError, match="pixel=true"):
        cu.register_points(9, [{"x": 100, "y": 80}], capture_id=out["capture_id"])
    mapped = cu.register_points(**params, points=[{"x": 100, "y": 80}])
    target = cu.resolver.resolve(7, 9, mapped["registered"][0]["id"])
    assert (target.bounds.center.x, target.bounds.center.y) == (-650, 220)
    with pytest.raises(ComputerUseError):
        cu.register_points(**params, points=[{"x": 600, "y": 80}])
    desktop.win = replace(WIN, bounds=Rect(0, 0, 800, 600))
    with pytest.raises(ComputerUseError) as exc:
        cu.register_points(**params, points=[{"x": 100, "y": 80}])
    assert exc.value.code == ErrorCode.STALE_ELEMENT and len(desktop.shots) == 1


@pytest.mark.parametrize("region", [[-1, 0, 1, 3], [5, 0, 800, 8], [0, 0, 0, 1], [1, 2], [0, True, 1, 2]])
def test_reject_bad_region_before_capture(desktop, region):
    with pytest.raises(ComputerUseError):
        desktop.cu.observe(window_id=9, region=region, force_vision=True)
    assert not desktop.shots


def test_locate_act_and_observe_in_one_call(desktop, monkeypatch):
    cu = desktop.cu
    calls = []

    def act(**kwargs):
        calls.append(kwargs)
        return ActionResult(True, kwargs["element_id"], "press", "ax")

    monkeypatch.setattr(cu.dispatcher, "act", act)
    step = {"window_id": 9, "label": "保存", "role": "button", "action": "press"}
    out = cu.act_sequence([step], observe_window_id=9, observe_query="保存")
    assert out["ok"] and "e1 Button" in out["snapshot"]["tree"]
    assert len(calls) == 1 and calls[0]["quiet"] and not calls[0]["allow_risky"]
    assert not desktop.shots and desktop.reads == 2
    assert not cu.act_sequence([{**step, "label": "存"}])["ok"]
    desktop.nodes *= 2
    assert not cu.act_sequence([step])["ok"]
    desktop.nodes = desktop.nodes[:1]
    desktop.truncated = True
    assert not cu.act_sequence([step])["ok"]
    assert len(calls) == 1


def test_live_control_recheck_precedes_dispatch(desktop, monkeypatch):
    desktop.nodes[0].native_label = "保存"
    cu = desktop.cu
    cu.observe(window_id=9)
    monkeypatch.setattr(provider, "get_attrs", lambda *a: {"AXRole": "AXButton", "AXTitle": "已改变"})
    with pytest.raises(ComputerUseError) as exc:
        cu.act("e0", "press")
    assert exc.value.code == ErrorCode.STALE_ELEMENT
    assert not cu.observe(window_id=9)["cached"]


def test_agent_round_trips_with_and_without_combined_lookup(desktop, monkeypatch):
    from computer_use.agent.loop import Agent

    def act(**kwargs):
        assert not kwargs["allow_risky"]
        desktop.nodes[0].label = "已保存"
        return ActionResult(True, kwargs["element_id"], "press", "ax")

    def execute(steps):
        desktop.nodes[0].label = "保存"
        cu = srv.ComputerUse()
        monkeypatch.setattr(cu.dispatcher, "act", act)
        monkeypatch.setattr(cu, "quick", lambda text: {"matched": False})
        requests = []

        def chat(messages, tools):
            requests.append(json.dumps(messages, ensure_ascii=False))
            if len(requests) > len(steps):
                assert "已保存" in json.loads(requests[-1])[-1]["content"]
                return {"content": "完成"}
            name, args = steps[len(requests) - 1]
            return {"tool_calls": [{"id": name + str(len(requests)), "type": "function",
                                    "function": {"name": name, "arguments": json.dumps(args)}}]}

        out = Agent(cu, SimpleNamespace(chat=chat)).run("保存并复查")
        assert out["ok"] and out["model_calls"] == len(requests) == len(out["model_ms"])
        assert all(entry["ok"] for entry in out["tool_calls"])
        return out["model_calls"]

    assert execute([
        ("get_ui_tree", {"window_id": 9, "query": "保存"}),
        ("act", {"element_id": "e0", "action": "press"}),
        ("get_ui_tree", {"window_id": 9, "query": "已保存"}),
    ]) == 4
    assert execute([("act_sequence", {
        "steps": [{"window_id": 9, "role": "Button", "label": "保存", "action": "press"}],
        "observe_window_id": 9, "observe_query": "已保存",
    })]) == 2
    assert desktop.reads == 4 and not desktop.shots


def test_mcp_observation_returns_only_requested_content(desktop):
    app = srv.build_server()

    async def check():
        out = await app.call_tool("get_ui_tree", {"window_id": 9, "query": "保存"})
        assert not out.is_error and len(out.content) == 1
        assert "保存" in json.loads(out.content[0].text)["tree"] and not desktop.shots
        out = await app.call_tool("get_ui_tree", {"window_id": 9, "force_vision": True})
        assert not out.is_error and [c.type for c in out.content] == ["image", "text"]
        assert "path" not in out.content[1].text

    asyncio.run(check())


def test_pure_text_agent_rejects_image_arguments(desktop, monkeypatch):
    from computer_use.agent.llm import LLMConfig
    from computer_use.agent.loop import Agent

    monkeypatch.delenv("COMPUTER_USE_LLM_VISION", raising=False)
    cfg = LLMConfig.from_env()
    assert not cfg.vision
    monkeypatch.setenv("COMPUTER_USE_LLM_VISION", "1")
    assert LLMConfig.from_env().vision
    agent = Agent(desktop.cu, SimpleNamespace(config=cfg))
    desktop.nodes *= 1000
    assert agent._call_tool("get_ui_tree", {"window_id": 9, "strategy": "economy"})["channel"] == "ax"
    assert agent._call_tool("get_ui_tree", {"window_id": 9, "force_vision": True})["error"] == "VISION_DISABLED"
    assert agent._call_tool("register_points", {"window_id": 9})["error"] == "IMAGE_REQUIRED"
    assert not desktop.shots


def test_agent_png_only_follows_complete_tool_batch_once(desktop, monkeypatch):
    from computer_use.agent.llm import LLMConfig
    from computer_use.agent.loop import Agent

    def call(name, args):
        return {"id": name, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}

    replies = iter([
        {"tool_calls": [
            call("get_ui_tree", {"window_id": 9, "force_vision": True, "region": [5, 10, 200, 80]}),
            call("list_windows", {}),
        ]},
        {"tool_calls": [call("register_points", {
            "window_id": 9, "capture_id": "img1", "points": [{"x": 40, "y": 30}],
        })]},
        {"content": "已定位"},
    ])
    requests = []

    def chat(messages, tools):
        assert "register_points" in [t["function"]["name"] for t in tools]
        requests.append(json.dumps(messages, ensure_ascii=False))
        return next(replies)

    monkeypatch.setattr(desktop.cu, "quick", lambda text: {"matched": False})
    monkeypatch.setattr(desktop.cu, "list_windows", lambda: [WIN.to_dict()])
    agent = Agent(desktop.cu, SimpleNamespace(config=LLMConfig(vision=True), chat=chat))
    outcome = agent.run("查看图标")
    assert len(outcome["model_ms"]) == outcome["rounds"] == outcome["model_calls"] == 3
    assert outcome["tool_calls"][0]["channel"] == "vision"
    assert len(desktop.shots) == 1 and "v0" in requests[2]
    assert all("win9_test.png" not in r for r in requests)
    assert ["data:image/png;base64," in r for r in requests] == [False, True, False]
    assert [m["role"] for m in json.loads(requests[1])[-3:]] == ["tool", "tool", "user"]
    assert "base64" not in str(outcome)


def test_region_never_falls_back_to_full_capture(monkeypatch, tmp_path):
    monkeypatch.setattr(capture, "get_window", lambda _: WIN)
    monkeypatch.setattr(srv.permissions, "require_screen_recording", lambda: None)
    monkeypatch.setattr(srv.screens, "fit_rect", lambda _: (True, "", None))
    monkeypatch.setattr(capture, "_shoot_mac_cg", lambda *a, **kw: None)
    monkeypatch.setattr(capture, "_shoot", lambda *a: pytest.fail("不能截整窗"))
    with pytest.raises(ComputerUseError, match="局部截图失败"):
        capture.capture_window(9, tmp_path, region=[0, 0, 300, 200])
