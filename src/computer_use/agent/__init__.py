"""与厂商无关的桌面操作 agent：本地快命令 → OpenAI 兼容模型 → MCP 同一套动作。

只用标准库；不依赖 ChatGPT 账号登录，任何 OpenAI 兼容 Chat Completions 接口
（含模型自托管）都能用。MCP 宿主可以直接用工具；没有 MCP 客户端的场景下
``python -m computer_use.agent --text "..."`` 是等价入口。
"""

from .llm import LLMConfig, LLMError, OpenAICompatibleClient
from .loop import Agent, TOOL_NAMES

__all__ = [
    "Agent",
    "LLMConfig",
    "LLMError",
    "OpenAICompatibleClient",
    "TOOL_NAMES",
]
