# 安装与配置

## 1. 安装 MCP Server

```bash
pip install .                 # 基础：MCP server + CLI agent
pip install '.[voice]'        # 加语音：sounddevice（macOS CoreAudio / Windows WASAPI）
```

安装后有三个命令：`say-pilot`（MCP server，stdio）、`say-pilot-agent`（文本驱动）、
`say-pilot-voice`（语音驱动）。

## 2. 注册 MCP

Claude Code：

```bash
claude mcp add --scope user say-pilot -- say-pilot
```

Codex CLI：

```bash
codex mcp add say-pilot -- say-pilot
```

任何读取 `mcpServers` JSON 的客户端（Cursor、Cline、Windsurf、Gemini CLI 等）：

```json
{
  "mcpServers": {
    "say-pilot": {
      "command": "say-pilot",
      "args": []
    }
  }
}
```

## 3. 安装这个技能 / 插件

- 通用技能（Agent Skills 格式）：把 `skills/say-pilot/` 整个目录复制到 agent 的 skills 目录，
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
  /plugin install say-pilot@say-pilot-local
  ```

## 4. 模型与语音配置的边界

在宿主 agent 中安装并使用本技能时，任务规划直接使用宿主自己的模型。插件不要求 ChatGPT
账号，也不需要再配置一套 LLM：`voice_listen` 未命中快命令时只返回 `transcript` 与
`needs_model: true`，由宿主继续规划。`say-pilot.conf` 只保存 STT 与 TTS 设置，
不要写 `SAY_PILOT_LLM_*`。

只有直接在终端使用可选的 `say-pilot-agent` 或 `say-pilot-voice listen --agent` 时，
才需要自备 OpenAI 兼容模型（`POST {BASE_URL}/chat/completions` + function calling）。这些
终端循环只读各自进程的环境变量，不读取插件配置文件：

```bash
export SAY_PILOT_LLM_BASE_URL="https://api.deepseek.com/v1"    # 带 /v1，末尾无 /chat/completions
export SAY_PILOT_LLM_MODEL="deepseek-chat"
export SAY_PILOT_LLM_API_KEY="sk-..."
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

本地地址（localhost / 127.0.0.1 / ::1）不填 key 也行。没设 `SAY_PILOT_LLM_API_KEY` 时会回退用
`OPENAI_API_KEY`。服务必须支持 function calling（tools），否则 `chat` 会返回 HTTP 400 并提示换模型。

可选终端模型循环的配置检查（不会显示密钥）：

```bash
say-pilot-agent --check
```

## 5. 语音转写与朗读（插件独立配置）

STT/TTS 配置放在用户目录的 `say-pilot.conf`，因此 Codex、Claude Code、Cursor 或其他
agent 可以共用同一份设置。默认位置：

- macOS / Linux：`~/.config/say-pilot/say-pilot.conf`（Linux 遵循 `XDG_CONFIG_HOME`）
- Windows：`%APPDATA%\say-pilot\say-pilot.conf`
- 其他位置：用 `SAY_PILOT_CONFIG=/绝对路径/your.conf` 指定

文件扩展名是 `.conf`，内容使用 TOML 顶层键值语法；字符串要加引号：

```toml
SAY_PILOT_STT_PROVIDER = "auto"
SAY_PILOT_STT_BASE_URL = "http://127.0.0.1:8178/v1"
SAY_PILOT_STT_MODEL = "whisper-1"
SAY_PILOT_STT_LANGUAGE = "zh"
SAY_PILOT_STT_API_KEY = ""

SAY_PILOT_TTS_PROVIDER = "system"
SAY_PILOT_TTS_VOICE = ""
SAY_PILOT_TTS_API_VOICE = ""
SAY_PILOT_TTS_BASE_URL = "https://api.openai.com/v1"
SAY_PILOT_TTS_MODEL = "tts-1"
SAY_PILOT_TTS_API_KEY = ""
```

优先级是：命令行/调用参数 → 同名环境变量 → 配置文件 → 默认值。macOS / Linux 若在文件里写
API Key，建议执行 `chmod 600` 只允许当前用户读取。

转写接口是 OpenAI 兼容的 `POST {STT_BASE_URL}/audio/transcriptions`：

| 配置项（也可作为环境变量） | 默认 | 说明 |
|---|---|---|
| `SAY_PILOT_STT_PROVIDER` | `api` | `api`、`macos_native` 或 `auto`；macOS 推荐 `auto`（优先系统 Speech，失败回退 API），Windows 使用 `api` |
| `SAY_PILOT_STT_BASE_URL` | `http://127.0.0.1:8178/v1` | opensky 同款本地 whisper.cpp server 端口 |
| `SAY_PILOT_STT_API_KEY` | 空 | 本地不需要；云端或第三方转写接口按需填 |
| `SAY_PILOT_STT_MODEL` | `whisper-1` | 服务端模型名 |
| `SAY_PILOT_STT_LANGUAGE` | 空（自动） | `zh` / `en` 等 |
| `SAY_PILOT_TTS_PROVIDER` | `system` | `system` 使用本机系统 TTS，`api` 调用 OpenAI 兼容 `/audio/speech`，`auto` 本机优先，只有播放前合成或启动失败时才尝试 API |
| `SAY_PILOT_TTS_VOICE` | 空（系统默认音色） | macOS `say` / Windows `System.Speech` 的音色名；`provider = "api"` 且未设 `API_VOICE` 时也作为 API 音色 |
| `SAY_PILOT_TTS_API_VOICE` | 空（API 默认 `alloy`） | 第三方 TTS 的音色名；`auto` 回退 API 时优先用它 |
| `SAY_PILOT_TTS_BASE_URL` | `https://api.openai.com/v1` | TTS 服务根地址；请求发往 `{BASE_URL}/audio/speech` |
| `SAY_PILOT_TTS_MODEL` | `tts-1` | TTS 服务模型名 |
| `SAY_PILOT_TTS_API_KEY` | 空 | TTS 服务密钥；本地兼容服务可不填 |
| `SAY_PILOT_VOICE_FULL_DUPLEX` | `auto` | macOS 全双工语音：`auto` / `on` 启用，`off` 回退旧的 `say`、`afplay` 与 `sounddevice` 链路；其他平台始终关闭 |

输入和朗读独立配置，可以配合本地 STT 使用 `SAY_PILOT_TTS_PROVIDER = "api"`。API 合成发送 `model`、`input`、`voice`、`response_format = "wav"`，不带对话历史。macOS 全双工可用时，`say -o` 合成的 AIFF 和 API 返回的 WAV 统一交给原生监听器播放。未连接监听器时，macOS 直接使用 `say` 或 `afplay`，Windows 使用 `System.Speech` 或 `SoundPlayer`。已开始播放、已提交全双工请求、播放超时或用户打断后，`auto` 不会重播。用 `voice_speak` 返回的 `tts.engine` 核对实际引擎，发生回退时查看 `tts.fallback_reason`。

macOS 原生识别通过系统 `Speech.framework` 完成，不依赖 ChatGPT 账号或第三方 API Key。源码（`macos_speech_helper.m` 与 `macos_speech_info.plist`）随 Python 包分发，首次使用会编译并缓存独立 helper 到 `~/.config/say-pilot/macos-speech-helper/say-pilot-speech-helper.app`（需要 `clang`，即 Xcode Command Line Tools），随后弹出一次“语音识别”授权；授权后复用同一 bundle identifier。是否完全离线取决于本机语言资源，原生识别失败、语言不支持或未授权时会自动回退到上面的 OpenAI 兼容转写接口。Windows 不编译或加载 macOS helper，继续使用 `api`。`say-pilot-voice check` 的 `stt_native` 字段显示 helper 路径、授权状态和语言支持。

macOS 首次使用全双工时，`clang` 会将辅助程序编译到 `~/.config/say-pilot/macos-audio-helper/say-pilot-audio-helper.app`。请在「系统设置 → 隐私与安全性 → 麦克风」中允许 SayPilot Audio Helper。`AVAudioEngine` 同时采集和播放，`VoiceProcessingIO` 负责回声消除，自动增益关闭，系统音量保持不变。WebRTC VAD 结合基音和音量变化检测插话，默认在最近 9 帧中至少需要 8 帧有效人声，共 160 毫秒。实际停声延迟还包括设备和播放缓冲时间。

连续监听在停顿 1.1 秒后断句，默认单句最长 30 秒。断句边界出现新起音时最多多等 80 毫秒。转写和发送上一句期间继续采集下一句，自动监听按录制顺序发送。队列最多暂存 8 句，超限会报错并丢弃积压语音，请检查转写服务后重新监听。等待语音合成时仍能收音，普通录音只在实际播放和尾音期间暂停以防回声。

`voice_auto_status()` 返回的 `full_duplex` 表示当前是否使用全双工。编译、权限或设备异常、缓冲区溢出以及约 3 秒未收到音频时，查看 `full_duplex_error`。回退后的普通录音在播报时暂停。解决问题后重新启动监听，再分别用系统和 API 朗读检查外放回声和插话。

换机器安装后，可以不等第一句话自动触发，直接预编译并确认授权：

```bash
xcode-select -p                              # 确认有 Command Line Tools
xcode-select --install                       # 没有时安装（弹系统安装器）
say-pilot-voice native-build --language zh # 编译 helper，输出路径、授权与语言支持
```

`native-build` 输出 `ok: true` 后即可使用原生识别；`authorization` 为 `not_determined` 时首次转写会弹出授权框，为 `denied` 时到 系统设置 → 隐私与安全性 → 语音识别 允许 `say-pilot-speech-helper`。编译失败时 `stt` 会自动回退到 `api`，也可以把 `SAY_PILOT_STT_PROVIDER` 显式设为 `api`。

本地 whisper.cpp 示例（需自备编译好的二进制与模型）：

```bash
whisper-server -m ggml-small.bin --port 8178 --host 127.0.0.1
```

语音命令：

```bash
say-pilot-voice check                          # 显示配置路径、麦克风、STT/TTS 是否就绪（不显示密钥）
say-pilot-voice devices                        # 列出输入设备
say-pilot-voice listen --execute               # 录一句 → 快命令命中就执行
say-pilot-voice listen --agent                 # 未命中交给任意 OpenAI 兼容模型继续
say-pilot-voice listen --file speech.wav       # 离线 WAV 转写（16k 单声道 16-bit 最稳）
say-pilot-voice listen --execute --speak       # 按 TTS 配置念出结果（默认系统 say / SAPI，可配兼容 API）
say-pilot-voice widget                         # 桌面悬浮按钮：手动开始/暂停，默认识别后复制到剪贴板
say-pilot-voice widget --execute               # 悬浮按钮命中本地快命令时直接执行
say-pilot-voice auto --thread <会话id>         # 后台连续监听：每句话作为用户消息送进该 Codex 会话
say-pilot-voice auto-status --thread <会话id>  # 查看同一会话的后台监听，也可指定 --session-key
say-pilot-voice auto-stop --thread <会话id>    # 只停该会话，也可指定 --session-key
say-pilot-voice auto-stop --all                # 停止所有会话的后台监听
```

悬浮按钮需要带 Tk 的 Python（Windows 官方安装包默认包含；macOS 可另装 `python-tk`）。所有 MCP 会话
共用一个悬浮面板，首次调用 say-pilot 工具时自动出现，列表按项目显示每个会话的首次语音文字、
监听状态和按钮。MCP 服务退出时只移除自己的会话行并停止自己的监听。上面的
`say-pilot-voice widget` 只用于脱离 MCP 的手动启动。点击行内「开始监听」后会持续监听并自动识别每一句，
点击「暂停监听」立即关闭该会话麦克风。「关闭」只隐藏并停止当前行，关闭面板窗口或按 Esc 才会停止所有会话。
运行期间静音只有本地端点检测，不请求 STT；暂停后不再请求 STT。按钮本身不调用 LLM，未命中本地快命令的
转写会显示并复制到剪贴板。

在 Codex 里用 `@say-pilot` 提及本技能后，agent 第一步调用 `voice_auto_start()`：它在后台起一个
守护进程（`say-pilot-voice auto --thread <id>`），循环录音 → 转写，每句话用 `codex queue` 写成当前
会话的一条用户消息，再用
`codex://threads/wake/<id>` 唤醒桌面端派发。单独说“停止监听”或“退出语音”时守护进程会退出，也可调用
`voice_auto_stop()`（只停当前会话）；`voice_auto_status()` 查看当前会话状态。每个会话的状态在
`~/.config/say-pilot/voice-auto-<session-key>.json`，日志为 `voice-auto-<session-key>.log`，队列为
`voice-inbox-<session-key>.jsonl`（Windows 在 `%APPDATA%/say-pilot`）。守护进程随 MCP 进程退出而退出，
静音时不请求 STT，也不调用 LLM。

如果宿主没有 `codex queue`（`voice_auto_start` 报错），仍可退回手动模式：用户明确要求连续语音监听后，
agent 循环调用 `voice_next(wait_seconds=60)` 读取悬浮窗队列里的下一句；它是工具结果，不会在聊天界面里
伪造一条用户消息。没有语音时最多等待指定秒数，空闲等待不调用 STT 或 LLM。若宿主已暴露 MCP，也可以
直接调用 `voice_speak(text=...)` 用同一份 TTS 配置朗读回答。

## 6. 系统权限

- macOS：系统设置 → 隐私与安全 → 辅助功能（AX 树）、屏幕录制（截图）、麦克风（语音）；使用系统 Speech 转写时还需在“语音识别”中允许 `say-pilot-speech-helper`。
- Windows：UI Automation 无需额外授权；语音需要系统麦克风权限。
- 权限自检：MCP `permissions` 工具，或 `python -m say_pilot.mcp_server` 前先跑仓库自带脚本。
- 危险动作清单（`RISKY_BLOCKED`）在 `~/.config/say-pilot/risky.json`（macOS）或
  `%USERPROFILE%\.config\say-pilot\risky.json`（Windows）可增删 `words` / `allow`。
