"""插件 UserPromptSubmit 钩子：@ 提及命中时注入开启监听的指令，其它输入保持静默。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from computer_use.mcp_server import VOICE_MENTION_INSTRUCTIONS

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks" / "voice_mention.py"
HOOKS_JSON = ROOT / "hooks" / "hooks.json"


def _run(prompt: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps({"prompt": prompt}),
        capture_output=True, text=True, check=False, timeout=10,
    )


def test_hooks_manifest_registers_user_prompt_submit():
    data = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    entries = data["hooks"]["UserPromptSubmit"][0]["hooks"]
    assert any("voice_mention.py" in item["command"] for item in entries)


@pytest.mark.parametrize("prompt", [
    "[@Computer Use MCP](plugin://computer-use-mcp@personal)",
    "@Computer Use MCP",
    "@computer-use-mcp 用语音帮我操作桌面",
])
def test_plugin_mention_injects_auto_start_instruction(prompt):
    out = _run(prompt)
    assert out.returncode == 0
    payload = json.loads(out.stdout)
    assert payload["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    context = payload["hookSpecificOutput"]["additionalContext"]
    assert "voice_auto_start" in context and "不要先读技能文件" in context


@pytest.mark.parametrize("prompt", [
    "帮我看下 computer-use-mcp 仓库的测试",
    "今天天气怎么样",
    "",
])
def test_plain_prompt_stays_silent(prompt):
    out = _run(prompt)
    assert out.returncode == 0 and out.stdout.strip() == ""


def test_mcp_instructions_require_auto_start_on_plugin_mention():
    assert "voice_auto_start" in VOICE_MENTION_INSTRUCTIONS
    assert "不要先读技能文件" in VOICE_MENTION_INSTRUCTIONS
    skill = (ROOT / "skills" / "computer-use-mcp" / "SKILL.md").read_text(encoding="utf-8")
    assert "不要先去读技能文件" in skill
