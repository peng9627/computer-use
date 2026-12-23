"""Agent 编排循环：快命令短路、工具回填、安全参数、轮数上限。"""

from __future__ import annotations

from computer_use.agent.llm import LLMError
from computer_use.agent.loop import TOOLS, Agent, _encode_result
from computer_use.types import ComputerUseError, ErrorCode


class FakeCu:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.quick_result: dict = {"matched": False}
        self.quick_error: Exception | None = None

    def quick(self, text, **kw):
        self.calls.append(("quick", {"text": text, **kw}))
        if self.quick_error is not None:
            raise self.quick_error
        return self.quick_result

    def list_windows(self, include_offscreen=False):
        self.calls.append(("list_windows", {"include_offscreen": include_offscreen}))
        return [{"window_id": 7, "pid": 1, "app": "Notes", "title": "t"}]

    def get_ui_tree(self, **kw):
        self.calls.append(("get_ui_tree", kw))
        return {"channel": "ax", "roots": [{"element_id": "e1", "label": "保存"}]}

    def act(self, **kw):
        self.calls.append(("act", kw))
        return {"ok": True, "action": kw.get("action")}

    def act_sequence(self, **kw):
        self.calls.append(("act_sequence", kw))
        return {"ok": True, "executed": 1}

    def wait_change(self, **kw):
        self.calls.append(("wait_change", kw))
        return {"changes": [], "timed_out": True}


class FakeClient:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen: list[dict] = []

    def chat(self, messages, tools=None, **kw):
        self.seen.append({"messages": [dict(m) for m in messages], "tools": tools})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


def test_quick_hit_short_circuits_before_any_model_call():
    cu = FakeCu()
    cu.quick_result = {"matched": True, "ok": True, "action": "scroll", "value": "down:3"}
    client = FakeClient([])
    out = Agent(cu, client).run("向下滚动三行")
    assert out["ok"] is True and out["handled_by"] == "quick"
    assert out["quick"]["value"] == "down:3"
    assert out["model_calls"] == 0 and out["model_ms"] == []
    assert client.seen == []


def test_quick_safety_block_is_final_and_not_handed_to_model():
    cu = FakeCu()
    cu.quick_error = ComputerUseError(ErrorCode.RISKY_BLOCKED, "危险", "先问用户")
    client = FakeClient([])
    out = Agent(cu, client).run("type 删除所有人")
    assert out["ok"] is False and out["error"] == "RISKY_BLOCKED"
    assert client.seen == []


def test_missing_front_window_falls_through_to_model():
    cu = FakeCu()
    cu.quick_error = ComputerUseError(ErrorCode.WINDOW_NOT_FOUND, "没有前台窗口")
    client = FakeClient([{"content": "当前没有可操作的前台窗口", "tool_calls": []}])
    out = Agent(cu, client).run("帮我看看")
    assert out["ok"] is True and out["handled_by"] == "model"


def test_tool_calls_are_executed_and_results_fed_back():
    cu = FakeCu()
    client = FakeClient([
        {"content": "", "tool_calls": [
            _tool_call("c1", "get_ui_tree", '{"window_id": 7, "query": "保存"}'),
        ]},
        {"content": "", "tool_calls": [
            _tool_call("c2", "act", '{"element_id": "e1", "action": "press"}'),
        ]},
        {"content": "已点击保存", "tool_calls": []},
    ])
    out = Agent(cu, client).run("点保存")
    assert out["ok"] is True and out["answer"] == "已点击保存"
    assert out["rounds"] == 3 and len(out["tool_calls"]) == 2
    assert cu.calls[1] == ("get_ui_tree", {"window_id": 7, "query": "保存"})
    assert cu.calls[2][0] == "act" and cu.calls[2][1]["allow_risky"] is False
    # 第一轮请求带 system + user；第二轮请求的末尾有 role=tool 的结果
    first = client.seen[0]["messages"]
    assert first[0]["role"] == "system" and first[1]["content"] == "点保存"
    second = client.seen[1]["messages"]
    tool_msgs = [m for m in second if m["role"] == "tool"]
    assert tool_msgs and tool_msgs[0]["tool_call_id"] == "c1"
    assert "e1" in tool_msgs[0]["content"]
    assert client.seen[0]["tools"] == TOOLS


def test_model_cannot_turn_on_allow_risky():
    cu = FakeCu()
    client = FakeClient([
        {"content": "", "tool_calls": [
            _tool_call("c1", "act", '{"element_id":"e1","action":"press","allow_risky":true}'),
        ]},
        {"content": "被安全规则拒绝", "tool_calls": []},
    ])
    out = Agent(cu, client).run("删掉它")
    assert out["ok"] is True
    assert all(name != "act" for name, _ in cu.calls)
    tool_msg = [m for m in client.seen[1]["messages"] if m["role"] == "tool"][0]
    assert "ARGUMENT_NOT_ALLOWED" in tool_msg["content"]


def test_bad_arguments_and_unknown_tools_are_reported_to_model():
    cu = FakeCu()
    client = FakeClient([
        {"content": "", "tool_calls": [
            _tool_call("c1", "get_ui_tree", "{not json"),
            _tool_call("c2", "format_disk", "{}"),
        ]},
        {"content": "完成", "tool_calls": []},
    ])
    Agent(cu, client).run("x")
    tool_msgs = [m["content"] for m in client.seen[1]["messages"] if m["role"] == "tool"]
    assert "BAD_ARGUMENTS" in tool_msgs[0]
    assert "UNKNOWN_TOOL" in tool_msgs[1]


def test_llm_error_is_returned_with_hint():
    cu = FakeCu()
    client = FakeClient([LLMError("boom", "check config")])
    out = Agent(cu, client).run("hi")
    assert out["ok"] is False and out["error"] == "LLM_ERROR"
    assert out["model_calls"] == 1 and out["rounds"] == 0
    assert out["hint"] == "check config"


def test_max_rounds_stops_the_loop():
    cu = FakeCu()
    call = {"content": "", "tool_calls": [_tool_call("c1", "list_windows", "{}")]}
    client = FakeClient([call, call])
    out = Agent(cu, client, max_rounds=2).run("loop")
    assert out["ok"] is False and out["error"] == "MAX_ROUNDS" and out["rounds"] == 2


def test_long_tool_result_is_truncated_with_guidance():
    text = _encode_result({"roots": ["x" * 100]}, limit=50)
    assert len(text) < 300 and "截断" in text and "query" in text
