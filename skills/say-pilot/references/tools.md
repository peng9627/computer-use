# say-pilot MCP 工具参考

结果以 JSON 返回，视觉结果另附图片。错误形如 `{"error": "<ErrorCode>", "message": "...", "hint": "..."}`。

| 工具 | 作用 | 关键参数 |
|---|---|---|
| `permissions` | 检查辅助功能 / 屏幕录制权限 | 无 |
| `list_windows` | 列出窗口（window_id、pid、app、title、bounds） | `include_offscreen` |
| `get_ui_tree` | 取节点或按需返回图像 | `pid`、`window_id`、`query`、`region`、`compact`、`refresh`、`strategy`、`for_action`、`max_nodes`、`max_depth`、`text_limit`、`max_dimension`、`force_vision` |
| `act` | 对 `e*` / `v*` / `c*` 节点执行一个动作 | `element_id`、`action`、`value`、`verify`、`quiet`、`allow_risky` |
| `quick` | 本地快命令：命中固定句式就不经过模型直接执行 | `text`、`pid`、`window_id`、`verify`、`quiet`、`allow_risky` |
| `act_sequence` | 合并精确定位、动作和复查 | `steps`、`stop_on_error`、`observe_window_id`、`observe_query`、`verify`、`quiet`、`allow_risky` |
| `screenshot` | 截取窗口并直接返回图像内容 | `window_id`、`fmt`、`max_dimension` |
| `wait_change` | 等界面变更通知 | `pid`、`window_id`、`timeout`、`notifications` |
| `register_points` | 登记模型看图给出的坐标，返回 `v*` 编号 | `window_id`、`points`、`pixel`、`capture_id`、`max_dimension` |
| `voice_listen` | 录一句话 → 转写 → 本地快命令 | `max_seconds`、`language`、`execute`、`allow_risky` |
| `voice_next` | 等当前会话悬浮语音窗的下一句转写，供同一会话连续接收语音 | `wait_seconds` |
| `voice_speak` | 按 TTS 配置朗读一段文字（系统 TTS 或 OpenAI 兼容接口） | `text` |
| `voice_auto_start` | 后台连续监听：每句话经 `codex queue` 作为用户消息送进当前会话 | `thread_id`、`language` |
| `voice_auto_stop` | 结束当前会话的后台连续语音监听（等价于说“停止监听”） | 无 |
| `voice_auto_status` | 查看当前会话后台监听是否在跑、送出几句、最近一句 | 无 |

## get_ui_tree

- `query` 只保留命中节点及祖先链，编号不变；`role=button` / `label=保存` 可组合。
- `max_nodes` / `max_depth` / `text_limit` 是采集硬上限，被裁时返回 `truncated` 与 `truncated_reason`。
- 默认返回带缩进的 `tree`。需要含 `id`、`role`、`label`、`value`、`bounds`、`actions` 的 `roots` 时传 `compact=false`。
- AX 树可在同一窗口复用最多 2 秒。查看 `cached` 和 `revision` 判断是否复用，传 `refresh=true` 强制重新采集。
- `balanced` 综合耗时、额外模型请求与输入量，`speed` 偏速度，`economy` 偏节约，`tree` 禁图。只阅读传 `for_action=false`。
- `region=[x,y,width,height]` 按窗口内逻辑坐标限定范围。需要图片时传 `force_vision=true`，默认长边上限 1280。
- CDP 节点 `c*` 的 bounds 是页面 CSS 像素，`act` 走 DOM 层。
- 视觉结果已附图。登记原图像素时传 `register_points(window_id=..., capture_id=..., pixel=true, points=[...])`，以图像左上角为原点，随后对 `v*` 调用 `act`。

## act_sequence

已知唯一控件时用 `{"window_id":9,"role":"Button","label":"保存","action":"press"}` 作一步，支持 `press`、`focus`、`set_value`。标题必须完整。传 `observe_window_id` 和可选的 `observe_query` 直接取回新节点。复查失败先确认界面状态，避免重放已执行的动作。

## act 的动作

| 通道 | 动作 | 说明 |
|---|---|---|
| 语义（AX / UIA） | `press`、`set_value`、`focus`、`increment`、`decrement` | 纯 IPC，不抢前台；`value` 对 `set_value` 是文本，对 `increment` 缺省用控件步长 |
| 注入（坐标 / 键盘） | `click`、`double_click`、`right_click`、`triple_click`、`middle_click`、`scroll`、`drag`、`type_text`、`key_press` | 需要目标窗口在前台（`quiet` 默认 `true` 会拦后台窗口）；`scroll` 的 value 形如 `down:3`；`drag` 的 value 是 `x,y` 终点 |
| 其他 | `activate` | 把窗口在本应用内提到最前 |

`verify: true` 会对注入动作做前后截图 diff，`change.changed=false` 时先重取树，不要瞎重试。

## quick 的句式

- 滚动：`scroll up|down [N]`、`向上/下滚动 N 行`、`下一页`、`上一页`、`scroll to top/bottom`、`滚到底`、`滚到顶`。
- 快捷键：`press <chord>` / `按 <chord>`（如 `cmd+shift+t`、`ctrl+c`、`alt+tab`、`enter`、`esc`、`space`）。
- 浏览器限定（必须当前窗口是已知浏览器）：`find`、`reload`、`new tab`、`close tab`、`go back`、`go forward`。
- 通用快捷键：`undo`、`redo`、`copy`、`paste`、`cut`、`select all`、`zoom in`、`zoom out`。
- 文本：`type <文本>`、`write <text>`、`输入 <文本>`（含「然后」的复合句不会命中）。
- 指针处点击：`click`、`double click`、`right click`、`单击`、`双击`、`右键点击`（作用于当前指针位置）。
- 重复：`again`、`a little more`、`再来一次`、`多一点`（15 秒内上一次成功滚动有效，more 减半）。

命中返回 `{matched: true, ok, action, value, intent, window_id, result, elapsed_ms}`；
未命中返回 `{matched: false, hint}`。

## act_sequence

```json
{
  "steps": [
    {"element_id": "e3", "action": "press"},
    {"text": "scroll down"},
    {"element_id": "e7", "action": "set_value", "value": "你好"}
  ],
  "observe_window_id": 101,
  "observe_query": "保存"
}
```

最多 50 步；`steps` 二选一：`{"text": ...}` 或 `{"element_id", "action", "value"}`。第一步失败即停并返回
`{ok: false, executed, total, stopped_early, steps}`；给了 `observe_window_id` 会附带新的 `snapshot`。

## voice_listen

- `execute: true`（默认）：转写后交给 `quick`，命中即执行；未命中返回 `{matched: false, needs_model: true}`，
  由宿主模型接着规划。
- `execute: false`：只转写。
- `language`：`zh` / `en` 等，默认由转写服务判断。
- 返回 `transcript`、`matched`、`ok`、`needs_model`；没有识别到语音时 `{ok: false, error: "NO_SPEECH"}`。

## voice_speak

- `text` 不能为空；`SAY_PILOT_TTS_PROVIDER` 默认 `system`（macOS `say` / Windows `System.Speech`，音色 `SAY_PILOT_TTS_VOICE`，留空用系统默认）。设为 `api` 时调用 OpenAI 兼容 `POST {SAY_PILOT_TTS_BASE_URL}/audio/speech`，模型 `SAY_PILOT_TTS_MODEL`（默认 `tts-1`），音色 `SAY_PILOT_TTS_API_VOICE`（默认 `alloy`；未设置且 `provider=api` 时沿用 `SAY_PILOT_TTS_VOICE`），密钥 `SAY_PILOT_TTS_API_KEY`。`auto` 先试系统 TTS，系统合成失败可回退 API。全双工监听器接收播放请求后或用户打断时不重播。
- 该工具不调用 LLM（`api` 只调用 TTS 语音合成接口），也不操作其它应用；成功返回
  `{ok: true, spoken: true, tts: {engine, provider, voice, api_voice, base_url, model, api_key_set}, chars}`；
  朗读失败返回 `PLATFORM_UNSUPPORTED`，`message` 含 HTTP 状态或连接错误摘要，`hint` 指出要检查的配置项，配置错误返回 `INTERNAL`。
- 点击面板某行的「打断朗读」会停止该会话的播放，返回 `ok: true`、`spoken: false`、`interrupted: true`。保留其他会话的播放，不重试被打断的朗读。
- 全双工监听确认用户语音插话时，返回 `ok: true`、`spoken: false`、`interrupted: true`、
  `barge_in: true`；此时停止旧计划并等待新的语音指令，不要再次调用 `voice_speak` 重试。暂停标记尚未解除时，
  旧任务新的 `voice_speak` 调用会返回 `VOICE_INTERRUPTED`。

## voice_next

- 读取当前 MCP 会话悬浮语音窗写入本机队列的下一条转写；`wait_seconds` 默认 30、上限 60。没有语音时最多等待该时长，
  空闲等待不调用 STT 或 LLM。
- 首次调用会忽略旧会话，只读取当前会话的悬浮窗队列；不同会话的队列相互隔离，同一句不会重复返回。
- 返回 `transcript` 时把它当作用户这一句的语音指令处理，然后再次调用；`PAUSED` 表示用户暂停了监听，
  `NOT_LISTENING` 表示还没有点击开始，`NO_SPEECH` 表示本次等待超时。
- 语音是当前会话里的工具结果；`voice_auto_start` 不可用时才用这条兜底路径。

## 实时插话与 VOICE_INTERRUPTED

- 当 `voice_auto_status()` 返回 `full_duplex: true` 时，当前会话在播放期间保持采集，确认插话后停止朗读。同一会话执行动作或等待界面变化时也可以被语音打断。
- 暂停期间 `act`、`quick`、`act_sequence` 会在下一次动作前返回 `VOICE_INTERRUPTED`；`act_sequence` 还会带
  `interrupted: true`、`executed` 和 `stopped_early`，未执行的后续步骤不会补跑。`wait_change` 会在等待期间提前退出并报同一错误。
- 收到 `barge_in: true` 或 `VOICE_INTERRUPTED` 后放弃旧计划，不要重试。新转写经自动模式的 `codex queue` 或手动模式的 `voice_next` 进入会话。仅匹配当前插话的消息能解除暂停。
- 空转写、识别或投递失败、监听停止后会清理本轮暂停。异常退出的暂停最多保留约 30 秒。已取消的操作批次不会恢复。已经发出的键鼠事件无法撤回，MCP 无法强行终止外部模型推理。

## voice_auto_start / voice_auto_stop / voice_auto_status

- `voice_auto_start(thread_id=None, language=None)`：起一个后台守护进程（脱离 MCP 进程存活），
  循环「录音 → 转写」；每句话经 `codex queue --thread <id>` 写成当前 Codex 会话的一条用户消息，
  再用 `codex://threads/wake/<id>` 唤醒桌面端派发。消息不附加 `[语音]` 标签，默认附带“请先调用 `voice_speak`
  朗读简短口头版”的提示；设置 `SAY_PILOT_VOICE_REPLY_HINT = "off"` 可去掉该提示。
- `thread_id` 留空时使用当前 MCP 请求的 `threadId`，由中间件自动传入；非 MCP CLI 场景才读取
  `CODEX_THREAD_ID` / `CODEX_SESSION_ID`。不会通过工作目录、数据库最近时间或最新文件猜测会话。
- 说“停止监听 / 退出语音 / 关闭监听 / stop listening”时守护进程自行退出，这句话不会入队。
  `voice_auto_stop()` 手动结束当前会话（幂等）；`voice_auto_status()` 返回 `running`、`pid`、`thread_id`、
  `delivered`、`last_transcript`、`status`（`starting` / `listening` / `stopped` / `error`）、`full_duplex`，回退时还会记录 `full_duplex_error`。
- 每个会话的状态文件为 `~/.config/say-pilot/voice-auto-<session-key>.json`，日志为
  `voice-auto-<session-key>.log`（Windows 在 `%APPDATA%/say-pilot`）。所有 MCP 会话共用一个悬浮面板，
  面板按项目列出会话。关闭某一行只停止并隐藏该会话，关闭面板窗口才会调用 `stop_all()` 停止全部会话；
  MCP 服务退出只移除自己的会话行。
  `voice_auto_start` 返回 `ok: false` 时看 `error`：`THREAD_NOT_FOUND`、
  `CODEX_CLI_NOT_FOUND`、`VOICE_AUTO_EXITED`（附日志尾部）、`MIC_ERROR`、`ConfigError`。
- 守护进程随 MCP 进程退出而退出（`--parent-pid` 看门狗），不调用 LLM；转写失败只记 `last_error`
  并继续监听。需要宿主是 Codex 桌面端（`codex queue` + `codex://` 深链）；其它宿主用 `voice_next`。
