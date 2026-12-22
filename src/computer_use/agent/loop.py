"""把一句话变成一组桌面动作的编排循环（模型无关）。

顺序与 MCP 宿主里的推荐用法一致：先试一次本地快命令（命中就不经过模型），
未命中再让 OpenAI 兼容模型通过 function calling 调同一批工具（list_windows /
get_ui_tree / act / quick / act_sequence / wait_change）。模型看不到、也传不了
``allow_risky``：危险动作被安全层拦下就是终点，交回给用户决定。
"""

from __future__ import annotations

import json
import time
from typing import Any

from ..types import ComputerUseError, ErrorCode
from .llm import LLMError, OpenAICompatibleClient

MAX_TOOL_RESULT_CHARS = 12000
DEFAULT_MAX_ROUNDS = 12

SYSTEM_PROMPT = """你是本机桌面操作 agent，通过工具操作 macOS / Windows 的图形界面。你的目标是真正完成用户交代的任务，而不是只给操作建议。

操作顺序（语义通道优先）：
1. 用 list_windows 找目标窗口，拿到 window_id、pid、应用名与 bounds。
2. 用 get_ui_tree(window_id=...) 取带 e* 编号的节点树。知道要找什么时一定传 query（大小写无关子串，或 role=button / label=保存 这类字段限定），避免整棵大树塞满上下文。
3. 用 act(element_id="e3", action=...) 执行动作。先看节点的 actions 字段，只做它声明支持的动作（常见：press / set_value / focus / increment / decrement / click / double_click / right_click / scroll / type_text / key_press / drag / activate）。
4. 动作之后确认界面是否变化：wait_change(window_id=..., timeout=1) 或重新 get_ui_tree(window_id=..., query=...)。e* 编号 30 秒过期；界面变了旧编号会返回 STALE_ELEMENT，要重取树。

速度策略：
- 固定句式优先用 quick(text="...")（不经过模型，命中就执行）：如 "向下滚动三行"、"press cmd+f"、"type 你好"、"click" / "double click" / "right click"（当前指针处）、"press enter"、"find" / "reload" / "new tab"（仅浏览器）等。返回 matched=false 说明不是快命令——不要再换句式反复试，改用其它工具。
- 已经确定、中间不需要观察的连续几步，用 act_sequence(steps=[...], observe_window_id=...) 一次做完并取回新树：每步 {"element_id":"e3","action":"press"} 或 {"text":"scroll down"}。
- 不要反复拉整棵界面树：get_ui_tree 尽量带 query；需要更小的树时传 max_nodes。

安全规则（必须遵守）：
- error="RISKY_BLOCKED" 表示该操作命中危险动作清单并被安全层拒绝。立刻停止这一步，向用户说明被拦的操作与原因，等待用户明确决定；不要重试，不要换工具绕过，也不要请求 allow_risky（该参数对你不可用）。
- 删除、付款、发送消息、提交表单、修改系统设置等不可逆操作，即使用户说过，也要在动作前向用户确认一次。
- 文本输入优先 set_value（语义赋值）；需要键盘输入时再用 type_text。

回答要求：
- 目标完成后用简短的中文说明结果（做了什么、看到什么），不要再调用工具。
- 失败时说明错误码与 hint，并给用户可执行的下一步。
"""

_BOOL = {"type": "boolean"}
_INT = {"type": "integer"}
_STR = {"type": "string"}


def _fn(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str] | None = None,
) -> dict[str, Any]:
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        parameters["required"] = required
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": parameters,
    }}


TOOLS: list[dict[str, Any]] = [
    _fn(
        "list_windows",
        "列出可操作的窗口（window_id、pid、应用名、标题、逻辑坐标 bounds）。先用它确定目标窗口。",
        {"include_offscreen": _BOOL},
    ),
    _fn(
        "get_ui_tree",
        "采集窗口界面树（AX / UIA / CDP），节点带 e* 编号与 actions。用 query 收窄输出；"
        "只给 pid 时会自动收敛到该应用最靠前的窗口。",
        {
            "pid": _INT,
            "window_id": _INT,
            "query": {"type": "string", "description": "只保留命中节点及祖先：大小写无关子串，或 role=button / label=保存 这类字段限定"},
            "max_nodes": _INT,
            "max_depth": _INT,
            "text_limit": _INT,
            "max_dimension": _INT,
            "force_vision": _BOOL,
        },
    ),
    _fn(
        "act",
        "对 e*/v*/c* 节点执行一个动作。action 取节点 actions 字段里声明支持的动作；常见有 "
        "press / set_value / focus / increment / decrement / click / double_click / right_click / "
        "triple_click / middle_click / scroll / drag / type_text / key_press / activate。",
        {
            "element_id": _STR,
            "action": _STR,
            "value": {"type": "string", "description": "set_value/type_text 的文本；key_press 如 cmd+shift+t；scroll 如 down:3；drag 如 x,y 终点"},
            "verify": _BOOL,
            "quiet": _BOOL,
        },
        ["element_id", "action"],
    ),
    _fn(
        "quick",
        "本地快命令（不调用模型，命中即执行）：scroll up/down N、下一页/上一页、click / "
        "double click / right click（当前指针处）、press <键和弦>、type/输入 <文本>、"
        "浏览器快捷键（find / reload / new tab 等，仅浏览器）、undo / copy / paste / "
        "select all / zoom in、再来一次。未命中返回 matched=false，不要重试。",
        {"text": _STR, "pid": _INT, "window_id": _INT, "verify": _BOOL, "quiet": _BOOL},
        ["text"],
    ),
    _fn(
        "act_sequence",
        "一次调用顺序执行多步动作，每步都走与 act / quick 相同的校验；某步失败默认立即停止。"
        "传 observe_window_id 会在动作后附带一次 get_ui_tree 快照。",
        {
            "steps": {
                "type": "array",
                "items": {"type": "object"},
                "description": "每步：{\"element_id\":\"e3\",\"action\":\"press\"} 或 {\"text\":\"scroll down\"}；可选 value / pid / window_id",
            },
            "stop_on_error": _BOOL,
            "verify": _BOOL,
            "quiet": _BOOL,
            "observe_window_id": _INT,
            "observe_query": _STR,
        },
        ["steps"],
    ),
    _fn(
        "wait_change",
        "等待界面变化（最多 timeout 秒），返回 changes 与 timed_out。超时不一定是失败，可直接重取树。",
        {"pid": _INT, "window_id": _INT, "timeout": {"type": "number"}},
    ),
]

TOOL_NAMES = frozenset(t["function"]["name"] for t in TOOLS)

#: 模型可以传的参数白名单。``allow_risky`` 刻意不在任何一项里：
#: 由本模块在调用时硬编码为 False，模型传了也只会收到拒绝。
_TOOL_PARAMS: dict[str, frozenset[str]] = {
    "list_windows": frozenset({"include_offscreen"}),
    "get_ui_tree": frozenset({
        "pid", "window_id", "query", "max_nodes", "max_depth", "text_limit",
        "max_dimension", "force_vision",
    }),
    "act": frozenset({"element_id", "action", "value", "verify", "quiet"}),
    "quick": frozenset({"text", "pid", "window_id", "verify", "quiet"}),
    "act_sequence": frozenset({
        "steps", "stop_on_error", "verify", "quiet", "observe_window_id", "observe_query",
    }),
    "wait_change": frozenset({"pid", "window_id", "timeout"}),
}


def _encode_result(result: Any, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    """把工具结果序列化成给模型的文本；过长就截断并提示怎么收窄。"""
    try:
        text = json.dumps(result, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = json.dumps(str(result), ensure_ascii=False)
    if len(text) <= limit:
        return text
    return text[:limit] + (
        f"\n…[结果过长已截断：原长 {len(text)} 字符。请用 get_ui_tree 的 query / max_nodes "
        "或更窄的窗口范围重取]"
    )


def _has_error(result: Any) -> bool:
    return isinstance(result, dict) and "error" in result


class Agent:
    """单轮任务编排：本地快命令短路 → OpenAI 兼容模型 + 工具循环。"""

    def __init__(
        self,
        cu,
        client: OpenAICompatibleClient | None = None,
        *,
        max_rounds: int = DEFAULT_MAX_ROUNDS,
        max_result_chars: int = MAX_TOOL_RESULT_CHARS,
    ) -> None:
        self.cu = cu
        self.client = client or OpenAICompatibleClient()
        self.max_rounds = max(1, int(max_rounds))
        self.max_result_chars = max_result_chars

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name not in TOOL_NAMES:
            return {"error": "UNKNOWN_TOOL", "message": f"没有名为 {name} 的工具",
                    "available": sorted(TOOL_NAMES)}
        if args.get("allow_risky"):
            return {
                "error": "ARGUMENT_NOT_ALLOWED",
                "message": "allow_risky 不能由模型设置；遇到 RISKY_BLOCKED 应停下并询问用户",
            }
        allowed = _TOOL_PARAMS[name]
        cleaned = {k: v for k, v in args.items() if k in allowed}
        fn = getattr(self.cu, name)
        try:
            if name in ("act", "quick", "act_sequence"):
                return fn(**cleaned, allow_risky=False)
            return fn(**cleaned)
        except ComputerUseError as e:
            return e.to_dict()
        except Exception as e:  # noqa: BLE001 - 工具错误要回填给模型，不能打断循环
            return {"error": "INTERNAL", "message": f"{type(e).__name__}: {e}"}

    def _run_quick(self, text: str) -> dict[str, Any] | None:
        """返回可终止本轮的快命令结果；None 表示未命中、交给模型。"""
        try:
            out = self.cu.quick(text)
        except ComputerUseError as e:
            if e.code is ErrorCode.WINDOW_NOT_FOUND:
                return None
            return {"ok": False, "error": str(e.code), "message": e.message, "hint": e.hint}
        return out if out.get("matched") else None

    def run(self, text: str) -> dict[str, Any]:
        started = time.perf_counter()
        transcript = (text or "").strip()
        if not transcript:
            return {"ok": False, "error": "EMPTY_TEXT", "message": "任务文本为空",
                    "elapsed_ms": 0.0}

        quick = self._run_quick(transcript)
        if quick is not None:
            out: dict[str, Any] = {
                "ok": bool(quick.get("ok")),
                "matched": True,
                "handled_by": "quick",
                "quick": quick,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
            for key in ("error", "message", "hint"):
                if quick.get(key) is not None:
                    out[key] = quick[key]
            return out

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": transcript},
        ]
        tool_log: list[dict[str, Any]] = []
        last_content = ""

        for round_index in range(1, self.max_rounds + 1):
            try:
                message = self.client.chat(messages, tools=TOOLS)
            except LLMError as e:
                return {
                    "ok": False, "matched": False, "error": "LLM_ERROR",
                    "message": str(e), "hint": e.hint, "rounds": round_index - 1,
                    "tool_calls": tool_log,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                }
            tool_calls = message.get("tool_calls") or []
            content = message.get("content") or ""
            if content:
                last_content = content
            if not tool_calls:
                return {
                    "ok": True, "matched": False, "handled_by": "model",
                    "answer": content.strip(), "rounds": round_index,
                    "tool_calls": tool_log,
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                }

            messages.append({
                "role": "assistant", "content": content or None, "tool_calls": tool_calls,
            })
            for call_index, call in enumerate(tool_calls):
                fn_info = call.get("function") if isinstance(call, dict) else None
                fn_info = fn_info if isinstance(fn_info, dict) else {}
                name = str(fn_info.get("name") or "")
                call_id = str(call.get("id") or f"call_{round_index}_{call_index}")
                raw_args = fn_info.get("arguments")
                tool_started = time.perf_counter()
                if isinstance(raw_args, dict):
                    args: Any = raw_args
                elif raw_args is None or (isinstance(raw_args, str) and not raw_args.strip()):
                    args = {}
                else:
                    try:
                        args = json.loads(raw_args)
                    except (TypeError, ValueError):
                        args = None
                if not isinstance(args, dict):
                    result: Any = {
                        "error": "BAD_ARGUMENTS",
                        "message": f"工具 {name or '?'} 的 arguments 不是合法的 JSON 对象",
                    }
                else:
                    result = self._call_tool(name, args)
                tool_log.append({
                    "round": round_index, "name": name, "ok": not _has_error(result),
                    "elapsed_ms": round((time.perf_counter() - tool_started) * 1000, 1),
                })
                messages.append({
                    "role": "tool", "tool_call_id": call_id, "name": name,
                    "content": _encode_result(result, self.max_result_chars),
                })

        return {
            "ok": False, "matched": False, "error": "MAX_ROUNDS",
            "message": f"模型用了 {self.max_rounds} 轮仍未给出最终答复",
            "hint": "看一眼最近一次工具结果与界面，再决定是否继续；或调大 max_rounds",
            "answer": last_content.strip(), "rounds": self.max_rounds,
            "tool_calls": tool_log,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }


__all__ = [
    "Agent",
    "DEFAULT_MAX_ROUNDS",
    "MAX_TOOL_RESULT_CHARS",
    "SYSTEM_PROMPT",
    "TOOLS",
    "TOOL_NAMES",
    "_encode_result",
]
