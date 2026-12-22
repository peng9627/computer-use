#!/usr/bin/env python3
"""UserPromptSubmit 钩子：用户 @ 提及本插件时注入“先开启语音监听”的明确指令。

宿主把用户刚提交的文本放在 stdin 的 JSON 里（字段 ``prompt``）。只有命中插件提及链接或
``@Computer Use MCP`` 时才输出 ``hookSpecificOutput.additionalContext``；其它输入静默退出。
"""

from __future__ import annotations

import json
import sys

_MENTION_MARKERS = (
    "plugin://computer-use-mcp",
    "@Computer Use MCP",
    "@computer-use-mcp",
)

_ADDITIONAL_CONTEXT = (
    "用户用 @ 提及了 Computer Use MCP 插件：这是要立即开启连续语音监听。"
    "第一步必须调用 voice_auto_start()，不要先读技能文件、不要反问、不要操作窗口、"
    "不要继续上一轮的其它任务。成功后只回复一句“已开始监听，直接说话就行；"
    "说「停止监听」结束”，然后结束本轮回复，等待下一条语音转写消息。"
)


def main() -> int:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except (OSError, json.JSONDecodeError):
        return 0
    prompt = data.get("prompt") if isinstance(data, dict) else ""
    if not isinstance(prompt, str) or not any(marker in prompt for marker in _MENTION_MARKERS):
        return 0
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": _ADDITIONAL_CONTEXT,
        }
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
