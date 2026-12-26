---
name: say-pilot
description: >-
  操作本机 macOS 或 Windows 的桌面界面：找窗口、读无障碍界面树（AX / UIA / CDP）、点击、输入、
  滚动、拖拽。固定句式（滚动、快捷键、输入、指针处点击）走不经过模型的本地快命令，多步动作可合并成
  一次批量调用；支持语音输入（录音 → 转写 → 本地快命令或交回模型规划），被 @ 提及时自动开启
  连续语音监听，语音消息用 TTS 朗读回答。当用户要求打开或切换应用、点击按钮、填写表单、滚动页面、
  按快捷键、用语音控制电脑时使用。
license: MIT
compatibility: 需要 macOS 或 Windows 与 Say Pilot MCP Server（pip install .），可选语音依赖 sounddevice
metadata:
  version: "0.1.0"
---

# say-pilot：桌面操作技能

驱动 `say-pilot` MCP Server（macOS 与 Windows 同一套工具）。宿主里工具名可能带前缀（例如
`mcp__say-pilot__quick`），按你实际看到的名称调用即可。

## 被 @ 提及：立即开启自动语音监听

用户用 `@say-pilot` 提及本技能（或明确要用语音控制电脑）时，**第一步就调用
`voice_auto_start()`**：不用等用户说“开始监听”，也不要反问。它在后台起一个守护进程，持续
录音 → 转写，把每句话经 `codex queue` 作为用户消息送进当前会话。成功后只回一句
“已开始监听，直接说话就行；说「停止监听」结束”，然后结束本轮回复，等语音消息进来。

消息里只有插件提及（例如 `[@Say Pilot](plugin://say-pilot@personal)`）时更是如此：
**不要先去读技能文件、不要先探索或操作窗口、不要问用户要做什么、也不要接着做上一轮的任务**，
直接调用 `voice_auto_start()` 并回复上面那一句。

- 语音消息默认就是转写文本：照常规划执行，**回答时先调用 `voice_speak(text="...")` 把简短口头版
 读出来**，再给文字回复（长回答先提炼成两三句）。默认会在转写末尾附加提示，要求宿主调用
  `voice_speak`；设置 `SAY_PILOT_VOICE_REPLY_HINT = "off"` 可去掉提示，去掉后仍可直接调用。
- 收到语音消息时**不要**调用 `voice_next` 轮询，也不要让用户再发文字。
- 用户说“停止监听 / 退出语音”时守护进程自己退出（这句话不会入队）；需要手动停止时调用
  `voice_auto_stop()`（只停当前会话），`voice_auto_status()` 看当前会话状态。
- `voice_auto_start` 返回 `ok: false` 时把 `message` / `hint` 告诉用户：`THREAD_NOT_FOUND`
  表示找不到当前 Codex 会话，`CODEX_CLI_NOT_FOUND` 表示本机没有可用的 `codex` 命令。

## macOS 原生语音识别：换机器先编译辅助程序

macOS 上语音转写默认走系统 `Speech.framework`（`SAY_PILOT_STT_PROVIDER = "auto"`）。
它由一个独立的 Objective-C 辅助程序完成，源码随插件包分发，第一次使用时自动编译到
`~/.config/say-pilot/macos-speech-helper/say-pilot-speech-helper.app`。新机器首次
使用语音前，先确认编译和授权就绪，避免用户第一句话说完才发现缺工具链：

1. 确认有 `clang`（Xcode Command Line Tools）：`xcode-select -p`。没有就告诉用户执行
   `xcode-select --install`，装完再继续。
2. 预编译并查看授权：`say-pilot-voice native-build --language zh`（等价于
   `python -m say_pilot.voice native-build --language zh`）。返回 `ok: true` 且
   `authorization: authorized` 表示已就绪；`not_determined` 表示首次转写时还会弹一次系统
   授权框；`denied` 让用户到 系统设置 → 隐私与安全性 → 语音识别 里允许
   `say-pilot-speech-helper`。
3. 编译或授权失败不要卡住：把 `SAY_PILOT_STT_PROVIDER` 改成 `api` 即可走
   OpenAI 兼容转写接口；原生识别失败本身也会自动回退到 `api`。Windows 不编译 helper，
   只用 `api`。

`say-pilot-voice check` 的 `stt_native` 字段会显示 helper 路径、授权状态和语言支持，
排查时先看这一项。

## 快 → 慢的选择顺序

1. 首次需要确认权限时可将 `permissions` 与 `list_windows` 放在同一轮，按使用的通道检查权限。
2. 窗口未知时用 `list_windows` 拿 `window_id`、`pid`、应用名与窗口 bounds。明确的快命令可直接用第 4 步。
3. 需要定位时用 `get_ui_tree(window_id=..., query="...")`。已知名称优先传 `query`，可组合
   `role=button label=保存`。默认 `tree` 用缩进表示层级，按节点的 `actions` 操作。
   需要坐标传 `compact=false` 取 `roots`。已知唯一完整标题和角色可直接用下面的 `act_sequence`。
4. `quick("...")` —— 固定句式不经过模型直接执行：

   - 滚动：`向下滚动三行` / `scroll down 3` / `下一页` / `上一页` / `滚到底` / `滚到顶`
   - 按键：`press cmd+f`、`press ctrl+shift+t`、`press enter`、`press 回车`
   - 输入：`type 你好`、`输入 你好`
   - 指针处点击：`click` / `double click` / `right click` / `双击`
   - 浏览器限定（只在已知浏览器里生效）：`find`、`reload`、`new tab`、`close tab`、`go back`、`go forward`
   - 通用：`undo` / `copy` / `paste` / `cut` / `select all` / `zoom in` / `zoom out`
   - 15 秒内 `再来一次` / `again` / `a little more`（减半）重复上一次滚动

   返回 `matched: false` 表示不是快命令：**别再换句式重试**，改用 `act`。
5. 已确定的步骤尽量合并。例子为 `act_sequence(steps=[{"window_id":9,"role":"Button","label":"保存","action":"press"}], observe_window_id=9, observe_query="已保存")`。
   精确定位仅支持 `press`、`focus`、`set_value`，重名或节点不完整时拒绝执行。也可用
   `{"element_id":"e3","action":"press"}` 或 `{"text":"scroll down"}`。默认失败即停，核对返回的 `snapshot`。
6. `act(element_id, action, value=...)` —— 单步动作：`press` / `set_value` / `focus` /
   `increment` / `decrement`（语义通道），`click` / `double_click` / `right_click` / `scroll` /
   `drag` / `type_text` / `key_press`（注入通道）。文本输入优先 `set_value`，需要键盘时再 `type_text`。
7. 只有预期异步刷新时才需要 `wait_change(window_id=..., timeout=1)`。超时可用 `refresh=true` 重读。

`e*` / `v*` / `c*` 编号 30 秒过期，还会随界面变化失效：遇到 `STALE_ELEMENT`、或者刚做完会改界面的
动作（点击、提交、跳转）后，使用最新的 `snapshot` 或重新 `get_ui_tree`，不要拿旧编号继续点。

## 需要时

- **选择观察方式**。默认 `balanced` 兼顾耗时、额外模型调用和输入量。只阅读传 `for_action=false`。
  指定局部范围用 `region=[x,y,width,height]`，相对窗口左上角的逻辑坐标。敏感界面或纯文本模型传 `strategy="tree"`。
- **看颜色、图标或画布**。支持图片时可用 `get_ui_tree(window_id=..., force_vision=true, region=[...])` 直接取图。
  已收到图片无需再调 `screenshot`。用 `register_points(window_id=..., capture_id="原图编号", points=[...], pixel=true)`
  登记图内像素坐标，得到 `v*` 后再用 `act`，不要手算偏移或缩放。
- **语音输入**：`voice_listen(execute=true)` —— 录音 → 转写 → `quick`。返回 `matched: true` 表示已执行；
  返回 `needs_model: true` 表示这句话不是快命令，**由你**照常规划（不要再调 `voice_listen`）。
  只想转写就传 `execute: false`。没有麦克风时让用户用 CLI：`say-pilot-voice listen --file speech.wav`。
- **语音输出**：用户要求把回答读出来、或收到语音转写消息时，先形成简短口头版，再调用
  `voice_speak(text="...")`。它按 TTS 配置朗读（默认本机系统 TTS，也可走 OpenAI 兼容语音接口），不调用 LLM；长回答先提炼成两三句。
  用户可在朗读中通过悬浮面板「打断朗读」中止；返回 `interrupted: true` 时不要重试朗读。
- macOS 全双工可用时，确认人声插话会停止本会话的朗读并取消执行中的旧操作。若 `voice_speak` 返回
  `barge_in: true`，或后续动作返回 `VOICE_INTERRUPTED`，立即放弃旧计划的后续工具调用，不要重试当前动作；等待新语音进入会话
  （自动模式会作为新的用户消息到达，手动模式由 `voice_next` 返回），再按新指令重新规划。已经发出的单个鼠标或键盘事件不会撤回。
- **悬浮语音面板（多会话）** 按 MCP 请求的 `threadId` 区分会话。每行用第一句有效语音作为标题，显示项目名和监听状态。
  每句转写完成后，「最新识别」先显示文字，再更新发送状态。暂停后再开始会保留首句和最新识别。
  「打断朗读」只停止当前行的 TTS，`voice_speak` 返回 `interrupted: true` 属于正常打断。
  「关闭会话」停止该行的监听和朗读，关闭最后一行时面板退出。关闭整个窗口或按 `Esc` 会停止全部监听和朗读。
  Codex 可以保留共享 MCP 服务。重新开启已关闭的会话需要用户再次要求启动监听。
  不要另行启动 `say-pilot-voice widget`，也不要替用户点击开始或暂停。
  单独启动的悬浮窗默认只转写并把结果复制到剪贴板，手动 `--execute` 入口才会执行命中的本地快命令。
- **手动连续语音（兜底）**：`voice_auto_start` 不可用时（例如宿主没有 `codex queue`），用户明确要求
  连续语音监听后，先让用户点击悬浮窗的「开始监听」，再在同一轮里反复调用
  `voice_next(wait_seconds=60)`。每收到一条 `transcript`，就把它当作这位用户刚刚说的话继续规划、
  执行并回答（同样用 `voice_speak` 读出来），然后再次调用 `voice_next`。收到 `PAUSED` /
  `NOT_LISTENING`，或用户说出“停止监听 / 退出语音”时结束循环。`voice_next` 只会解除与本次转写匹配的暂停，已取消的旧计划不得继续。
  空闲等待期间不会调用 STT 或 LLM。
- **没有 MCP 工具时**：说明宿主还没有暴露 `say-pilot` MCP，先让用户在该 agent 里注册
  MCP。规划使用宿主自己的模型；不要把转写文本交给另一个会自建模型循环的 CLI 来代替宿主。

## 安全红线

- `RISKY_BLOCKED` 表示操作命中危险动作清单、被安全层拒绝：**停下**，把 `message` / `hint` 告诉用户并等
  用户明确决定。不要重试、不要换工具绕过，**不要传 `allow_risky=true`**。
- 删除、付款、发送消息、提交表单、改系统设置等不可逆动作：即使用户提过，执行前也要确认。
- `quiet` 默认 `true`，保护用户正在使用的窗口：遇到 `NOT_QUIET_CAPABLE` 不要擅自改成 `quiet=false`
  抢前台，先问用户。
- Windows 上 `type_text` 会先查键盘焦点落点；被拒时先用 `act(element_id, "focus")` 或改用 `set_value`。

## 出错先看

| 错误 | 含义 | 下一步 |
|---|---|---|
| `PERMISSION_DENIED` | 缺辅助功能 / 屏幕录制权限 | 让用户到系统设置授权后重试 |
| `STALE_ELEMENT` | 编号超 30 秒或界面已变 | 重新 `get_ui_tree` |
| `NOT_QUIET_CAPABLE` | 后台动作需要抢前台，被安静模式拒绝 | 问用户是否允许 `quiet: false` |
| `RISKY_BLOCKED` | 危险动作被拦 | 停下，问用户 |
| `WINDOW_NOT_FOUND` | 窗口已关或最小化 | 重新 `list_windows` |
| `PLATFORM_UNSUPPORTED` | 本机 / 本通道没有这项能力 | 换通道（语义 → 坐标 → 视觉 / CDP） |

参数与返回值细节见 [references/tools.md](references/tools.md)；安装、语音配置与可选终端模型循环见
[references/setup.md](references/setup.md)。
