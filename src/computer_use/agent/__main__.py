"""命令行入口：``python -m computer_use.agent --text "帮我..."``。"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .llm import LLMConfig
from .loop import DEFAULT_MAX_ROUNDS, Agent


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="computer-use-agent",
        description="用任意 OpenAI 兼容模型驱动本机桌面操作（不需要 ChatGPT 账号登录）。",
    )
    parser.add_argument("--text", "-t", help="要做的事，例如：在备忘录里新建一条并输入你好")
    parser.add_argument("--max-rounds", type=int, default=DEFAULT_MAX_ROUNDS,
                        help=f"模型最多来回几轮（默认 {DEFAULT_MAX_ROUNDS}）")
    parser.add_argument("--check", action="store_true", help="只打印当前模型配置（不显示密钥）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.check:
        _print_json({"llm": LLMConfig.from_env().public_dict()})
        return 0
    if not args.text:
        _print_json({"ok": False, "error": "NO_TEXT",
                     "message": "需要 --text，或 --check 查看配置"})
        return 2
    cfg = LLMConfig.from_env()
    if not cfg.configured():
        _print_json({
            "ok": False, "error": "LLM_NOT_CONFIGURED",
            "message": "没有可用的模型配置",
            "hint": "设置 COMPUTER_USE_LLM_API_KEY（或 OPENAI_API_KEY）、"
                    "COMPUTER_USE_LLM_BASE_URL 与 COMPUTER_USE_LLM_MODEL；"
                    "本地模型（Ollama 等）不需要 key，把 BASE_URL 指到 127.0.0.1 即可",
            "llm": cfg.public_dict(),
        })
        return 1
    from ..mcp_server import ComputerUse

    outcome = Agent(ComputerUse(), max_rounds=args.max_rounds).run(args.text)
    _print_json(outcome)
    return 0 if outcome.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
