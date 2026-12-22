# 安装与配置

## 1. 安装 MCP Server

```bash
pip install .                 # 基础：MCP server + CLI agent
pip install '.[voice]'        # 加语音：sounddevice（macOS CoreAudio / Windows WASAPI）
```

安装后有三个命令：`computer-use`（MCP server，stdio）、`computer-use-agent`（文本驱动）、
`computer-use-voice`（语音驱动）。

## 2. 注册 MCP

Claude Code：

```bash
claude mcp add --scope user computer-use -- computer-use
```

Codex CLI：

```bash
codex mcp add computer-use -- computer-use
```

任何读取 `mcpServers` JSON 的客户端（Cursor、Cline、Windsurf、Gemini CLI 等）：

```json
{
  "mcpServers": {
    "computer-use": {
      "command": "computer-use",
      "args": []
    }
  }
}
```

## 3. 安装这个技能 / 插件

- 通用技能（Agent Skills 格式）：把 `skills/computer-use/` 整个目录复制到 agent 的 skills 目录，
  比如 `~/.claude/skills/`、`~/.codex/skills/`、`~/.agents/skills/`。
  仓库自带安装器：

  ```bash
  python scripts/install_skill.py                 # 自动探测已有 agent 目录
  python scripts/install_skill.py --dir ~/.claude/skills
  python scripts/install_skill.py --register-mcp  # 顺带用 claude / codex CLI 注册 MCP
  ```

- Claude Code 插件（含技能 + `.mcp.json`）：

  ```text
  /plugin marketplace add <本仓库的本地路径或 git 地址>
  /plugin install computer-use@computer-use-local
  ```

## 4. 任意 OpenAI 兼容模型（不需要 ChatGPT 账号）

`computer-use-agent` 与 `voice_listen --agent` 用 `POST {BASE_URL}/chat/completions` + function calling；
任何兼容服务都行，密钥只从环境变量读：

```bash
export COMPUTER_USE_LLM_BASE_URL="https://api.deepseek.com/v1"    # 带 /v1，末尾无 /chat/completions
export COMPUTER_USE_LLM_MODEL="deepseek-chat"
export COMPUTER_USE_LLM_API_KEY="sk-..."
```

| 服务 | BASE_URL 示例 | 模型名示例 |
|---|---|---|
| OpenAI API（标准 API Key） | `https://api.openai.com/v1` | `gpt-4o-mini` |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 通义千问（DashScope 兼容模式） | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| Moonshot / Kimi | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| OpenRouter | `https://openrouter.ai/api/v1` | `openai/gpt-4o-mini` 等 |
| Ollama（本地） | `http://127.0.0.1:11434/v1` | `qwen2.5:7b`（需支持 tools） |
| LM Studio（本地） | `http://127.0.0.1:1234/v1` | 已加载的模型名 |
| vLLM（自托管） | `http://127.0.0.1:8000/v1` | 你的模型名 |

本地地址（localhost / 127.0.0.1 / ::1）不填 key 也行。没设 `COMPUTER_USE_LLM_API_KEY` 时会回退用
`OPENAI_API_KEY`。服务必须支持 function calling（tools），否则 `chat` 会返回 HTTP 400 并提示换模型。

检查配置（不会显示密钥）：

```bash
computer-use-agent --check
computer-use-voice check
```

## 5. 语音转写与朗读

转写接口也是 OpenAI 兼容的 `POST {STT_BASE_URL}/audio/transcriptions`：

| 变量 | 默认 | 说明 |
|---|---|---|
| `COMPUTER_USE_STT_BASE_URL` | `http://127.0.0.1:8178/v1` | opensky 同款本地 whisper.cpp server 端口 |
| `COMPUTER_USE_STT_API_KEY` | 空 | 本地不需要；云端或第三方转写接口按需填 |
| `COMPUTER_USE_STT_MODEL` | `whisper-1` | 服务端模型名 |
| `COMPUTER_USE_STT_LANGUAGE` | 空（自动） | `zh` / `en` 等 |

本地 whisper.cpp 示例（需自备编译好的二进制与模型）：

```bash
whisper-server -m ggml-small.bin --port 8178 --host 127.0.0.1
```

语音命令：

```bash
computer-use-voice check                          # 麦克风 / 转写 / 模型是否就绪
computer-use-voice devices                        # 列出输入设备
computer-use-voice listen --execute               # 录一句 → 快命令命中就执行
computer-use-voice listen --agent                 # 未命中交给任意 OpenAI 兼容模型继续
computer-use-voice listen --file speech.wav       # 离线 WAV 转写（16k 单声道 16-bit 最稳）
computer-use-voice listen --execute --speak       # 用系统 TTS 念出结果（macOS say / Windows SAPI）
```

## 6. 系统权限

- macOS：系统设置 → 隐私与安全 → 辅助功能（AX 树）、屏幕录制（截图）、麦克风（语音）。
- Windows：UI Automation 无需额外授权；语音需要系统麦克风权限。
- 权限自检：MCP `permissions` 工具，或 `python -m computer_use.mcp_server` 前先跑仓库自带脚本。
- 危险动作清单（`RISKY_BLOCKED`）在 `~/.config/computer-use/risky.json`（macOS）或
  `%USERPROFILE%\.config\computer-use\risky.json`（Windows）可增删 `words` / `allow`。
