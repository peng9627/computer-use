# say-pilot

桌面自动化的 MCP Server，支持 **macOS 与 Windows**。语义树为主路径（macOS 走 Accessibility / AX，Windows 走 UI Automation / UIA），视觉截图 + 坐标注入为兜底，三条通道共用同一套 `element_id → action` 抽象。

设计文档见 [DESIGN.md](./DESIGN.md)。

后续优化路线见 [docs/optimization-roadmap.md](./docs/optimization-roadmap.md)。

## 当前状态

**骨架可运行，AX 主路径已在真机上跑通并修掉一批采集/降级缺陷**。

| 模块 | 状态 |
|---|---|
| 类型 / 权限探测 / 窗口枚举 | ✅ 真机验证；按 pid 定位窗口（桌面背景层与 1px 代理窗口已排除） |
| 视觉截图 + 坐标换算 | ✅ 真机验证（3360×2050 像素 → scale 2.0，宽高一致；`png` / `jpeg` / `jpg` / `tiff` 四格式的像素尺寸与逻辑尺寸均正确） |
| AX 树采集与裁剪 | ✅ **真机验证**：文本编辑 5 节点 / 备忘录 100 / 访达按窗口 1609；采集阶段对网页区域与滚动条族直接停爬（Chrome 4236ms → 94ms） |
| AX 语义动作 | ✅ **真机验证**：press（访达返回 6.5ms）、set_value（备忘录搜索框，读回一致）、focus（文本区 3.1ms）、`increment`/`decrement`（系统设置「声音」页的输出音量滑块：0.3125→0.4125→0.5125→0.4125，每步 +0.1，边界 0.0~1.0；滑块已在最大值时 `increment` 返回 ok 但值不变） |
| UIA 语义通道（Windows） | ✅ **真机验证**：计算器 `get_ui_tree` → `channel="uia"` 54 节点；`press` 命中 `InvokePattern` 驱动 `7+5=12`，全程未切前台。`snapshot` 用 `ControlViewWalker` 递归拿 `depth`，`press` 依次试 Invoke → Toggle → SelectionItem |
| Resolver / Dispatcher / 安全检查 | ✅ macOS 最近一轮 789 passed / 11 skipped（11 项跳过全是「需要 Windows 与 Windows PowerShell 5.1」的 UIA 集成用例）；Windows 侧实测 700 passed / 6 skipped（6 项跳过全因缺 pyobjc，即 macOS 专属用例在 Windows 上跑不了）。覆盖降级、焦点等价、视觉坐标登记、CDP、AXObserver、修饰键/滚动/右键/双击/三击/中键/拖拽、TIFF 像素定位、安静模式、句柄 TTL、审计接线、AX 元素指针动作投影、临时目录回收、死导入扫描、采集停爬等价性、元素身份键、UIA 层级还原与通道分流、UIA 降级来源标记、Windows 侧 CDP 优先级、权限 `ok` 的平台分支、真机 WPF InvokePattern、真机 WPF ScrollPattern（含边界与不可滚判定）、树查询裁剪、采集预算与截断原因、工具注解、`set_value` 可写性探测、截图硬水位、`type_text` 键盘落点校验、CDP 节点 `actions`、CDP JS 异常上抛与滚动边界 `AT_EDGE`、`activate` 的 AX 返回码判定（见下条）、Windows `drag` 中间帧归一化与副屏坐标系、macOS 粘贴还原时序与 `NSPasteboard` 快照重建、`RangeValue` 步长的 `NaN` 防护、快命令与批量动作、语音端点检测与转写、OpenAI 兼容模型环回、技能/插件安装 |
| `activate` 的 AX 返回码判定 | ✅ **真机验证 + 单测**：`AXRaise` 与 `AXFocused` 都检查返回码（真机复现：文本编辑的 `AXHelpTag` 上 `AXRaise`→-25206、`AXFocused`→-25205，改造前直接 `return`，把一次完全没生效的置焦报告成 `ok=true / detail="AXRaise e3"`）。成功路径也验过：同应用两个窗口时对旧窗口 `activate`，z-order `[782, 754] → [754, 782]`，前台应用不变 |
| 树节点 `actions` | ✅ **真机验证**：`get_ui_tree` 返回的节点带支持的动作（AX 由 `AXUIElementCopyActionNames` 映射、UIA 由 Pattern 实测、CDP 按角色 + `focusable`/`disabled`/`readonly` 属性推断），不靠模型猜；`set_value` 额外探 `AXUIElementIsAttributeSettable`（它不是动作名，探测不出来），密码框不探也不报。只在非空时输出，静态文本不占 token |
| 采集预算（`get_ui_tree`） | ✅ 单测覆盖：`max_nodes` / `max_depth` / `text_limit` 可按调用收紧，不传时默认值等于各通道历史常量（AX 3000/40/不截、UIA 4000/1000），输出与旧版逐字节相同；被裁时带 `truncated_reason` |
| 工具注解 | ✅ 端到端验证：十一个工具全部声明 `ToolAnnotations`，`act` / `quick` / `act_sequence` / `voice_listen` 标 `destructiveHint`；只读类（`permissions` / `list_windows` / `get_ui_tree`）标 `readOnlyHint` + `idempotentHint` |
| `type_text` 剪贴板还原（macOS） | ✅ **真机验证**：四个场景（ASCII / 中文含标点 / emoji / 305 字符长文本）全部落地且读回一致；剪贴板哨兵在调用后仍完整存在。修掉两个缺陷：①`NSPasteboardItem` 没有 `copyWithZone:`，旧代码 `item.copy()` 抛异常使快照恒为 `None`，还原被跳过——每次 `type_text` 都会把用户剪贴板永久换成粘贴文本（实测哨兵消失）；改为按 UTI `dataForType:` 深拷贝 + `setData_forType:` 重建。②`Cmd+V` 后立刻还原会让目标应用读到旧内容，表现为「返回 ok 但一个字没进去」（冷启动进程 4/4 复现）；改为等 `PASTE_RESTORE_DELAY_SEC=0.08` 再还原，复测 3/3 落地 |
| `type_text` 键盘落点校验（Windows） | ✅ 拒绝侧 + 放行侧均有真机证据：注入前读 UIA `FocusedElement`，焦点 ≠ 目标 / 不在本窗口 / 不是可编辑控件 / 只读一律拒绝，且拒绝发生在注入之前；读不了焦点时只放行「窗口内唯一可编辑控件」。拒绝侧：隔离桌面上的 WPF 夹具拿不到真实键盘焦点（`in_window=false`），两个输入框都报 `RISKY_BLOCKED`。放行侧：用 `CreateProcessW` + `lpDesktop="winsta0\Default"` 把同一夹具放到交互桌面后，`focus` → `focus_state` 报 `has_focus=True / in_window=True / is_edit=True / aid=txtInput`，`assert_typing_target` 正常放行并返回「焦点在输入控件 txtInput」。再往下 `SendInput` 被本机策略拒绝（`0/20`，错误 5），那是注入层限制，不是校验逻辑 |
| 截图几何 fail-closed | ✅ 单测覆盖：`screens.fit_rect` 先判窗口是否完整落在一块显示器内，不完整或比例不自洽时 `screenshot` / 视觉降级**不交出图**，返回 `OUT_OF_BOUNDS` + 恢复指引；`register_points(pixel=true)` 同样拒换算 |
| AX 动作结果三态 | ✅ 单测覆盖：`SUCCESS` / `REJECTED` / `UNCERTAIN`。超时类错误（`kAXErrorCannotComplete`）归入不确定，**不降级为点击**、不重试，返回「结果不确定，请重新观察」，审计记 `uncertain` |
| UIA 密码字段与写后回读 | ✅ 单测覆盖 + 只读控件真机验证：快照读 `IsPassword`，密码控件不读值（输出 `password: true`）、不报 `set_value`、写入口直接拒；`set_value` 写完回读精确比对，不一致报 `VALUE_NOT_APPLIED` 且只重读不重写。只读控件另走 `RISKY_BLOCKED`：`ValuePattern.SetValue` 对只读控件抛 `InvalidOperationException`、被 PowerShell 包成 `MethodInvocationException`，旧桥接只看顶层类型会归成 `EXCEPTION` → `INTERNAL`（真机踩到），现在前置判 `IsReadOnly` 并递归解包异常层；真机实测 `txtReadOnly` 报「是只读的，拒绝写入（当前值 'locked'）」 |
| `RangeValue` 步进 `NaN` 防护 | ✅ **真机验证**（WPF 夹具）+ 单测：不支持微调的控件返回 `SmallChange = double.NaN`，而 PowerShell 里 `NaN -le 0` 为 `False`，旧判据会把 `NaN` 带进加法、`SetValue(NaN)`，却仍回 `ok=true`。现改为 `[double]::IsNaN($step) -or $step -le 0`，`NaN` 时退化为步长 `1`。真机实测：`sldNaN` 读 5 → 6 → 读回 6；`sldMax`（已在最大 10）报 `AT_EDGE` 而不是假成功。WPF `Slider` 默认 `SmallChange=0.1`（不是 `1`），所以断言写「方向正确 + 回读一致 + step 非空」，写死步长会把正确实现判成失败 |
| MCP 工具面 | ✅ 15 个工具注册成功，工具层端到端验证通过（`quick` / `act_sequence` / `voice_listen` / `voice_next` / `voice_speak` / `voice_auto_start` / `voice_auto_stop` / `voice_auto_status`） |
| 快命令与批量动作 | ✅ 单测与 MCP 工具层验证：中英固定句式本地解析、重复滚动 15s 窗口、最多 50 步的批量执行与失败即停；都复用原有 Dispatcher 安全链 |
| 语音输入 | ✅ 端点检测、提前转写复用、MCP 工具、CLI 与 macOS 真实麦克风回环已测（系统朗读 → 内建麦克风 → STT 得到“请帮我打开浏览器。”）；Windows 端到端仍待 Windows 真机 |
| 语音输出与悬浮控制 | ✅ macOS 实测 MCP `voice_speak`、系统 TTS 回环与悬浮面板开始 / 暂停；多会话列表、thread 隔离、队列隔离与关窗全局停止已有自动化测试；Windows 分支有自动化测试，待真机验收 |
| 第三方模型与技能/插件 | ✅ 任意 OpenAI 兼容 Chat Completions 客户端已用本地回环 HTTP 验证；Agent Skill、Claude Code 插件清单与安装脚本已测；未对真实第三方服务或 Claude CLI 做端到端验证 |
| 按窗口 / 按 pid 精准采集 | ✅ 真实数据验证（访达全量 11s → 按窗口收敛；pid 自动收敛到最靠前窗口） |
| 按需视觉与节点复用 | macOS 已验证短时复用 AX 树、区域截图与坐标换算。自动选择会考虑耗时、预计模型调用次数和输入量 |
| CDP 浏览器通道 | ✅ **真机验证**：example.com 37 节点，`c0` DOM 点击成功跳转 iana.org；`focus` 与 `click` 已分离；节点带 `actions`（按角色 + 属性推断，已验 press 真触发监听器、`type_text` 真改 value）；`c*` 句柄绑定 `target_id` 并 30s 过期 |
| CDP 指针动作（`right_click` / `double_click` / `scroll`） | ✅ **真机验证**（headless Chrome + 自带事件记录页面）：右键得到 `[contextmenu, detail=0, button=2]` 且不混入普通 `click`；双击得到 `[click detail=1, click detail=2, dblclick detail=2]`；`scroll down:3` 使 `scrollY` 0→1932；容器内滚动作用在 `overflow:auto` 祖先上（`pane.scrollTop` 0→192）而窗口不动；滚到上下边界都报 `AT_EDGE`（容器 0→0 / 1380→1380） |
| AXObserver 增量等待（`wait_change`） | ✅ **真机验证**：Chrome 窗口 resize → `AXWindowResized`（`registered=6`, 13ms 返回） |
| 坐标注入动作面 | ✅ **真机验证**：`click` / `right_click` / `double_click` / `triple_click` / `middle_click` / `scroll` / `type_text` / `key_press`（多修饰键）；中键与三击用 CGEventTap 被动监听验过 `clickCount` 递到 3、`buttonNumber == 2`。`drag` 已补 macOS 真机证据（文本编辑文档内选中一段文本，源码 305ms，`drag (470.0, 269.0) -> (290.0, 111.0)`；起点可控性另验：`register_points` 登记 `(187,173)` 后 `drag` 起点即该点，回读 `AXSelectedText` 非空）；Windows 侧待真机验，但走查中发现并修掉了中间帧未归一化的缺陷（见下条） |
| Windows `drag` 中间帧坐标 | ✅ **走查发现 + 单测锁定**：拖拽中间帧原先把像素值直接塞进 `MOUSEEVENTF_ABSOLUTE` 的 `dx`/`dy`，而该字段空间是 0..65535——15 帧轨迹全部塌到屏幕左上角，按下/抬起各自带坐标不受影响，宿主侧表现是「按下了、抬起了、什么都没拖到」且不报错。另 `ABSOLUTE` 单独使用时只映射主屏，与 `SetCursorPos` 的虚拟桌面坐标混用会把副屏起点搬到主屏边缘。现改为统一走 `_move_input()`（`ABSOLUTE | VIRTUALDESK` + 按虚拟桌面换算）；用例逐帧断言范围与首/末帧位置，并覆盖负 origin 副屏 |
| UIA 语义滚动（`scroll` → `ScrollPattern`） | ✅ **真机验证**（WPF 夹具，可滚 `ScrollViewer` 内 60 行文本）：`down:1` 0%→1.10%、`down:3` 1.10%→10.68%、`up:1` 10.68%→9.59%，全程前台窗口未变；滚到边界报 `AT_EDGE`。`actions` 只在控件**自报可滚**时才给 `scroll`——静态容器同样暴露 `ScrollPattern` 但 `VerticallyScrollable=false` |
| 动作后界面变化校验（`verify=true`） | ✅ **真机验证**：打字 `0.00477`、放大一档 `0.01302`、静帧 `0.0`、点偏 `0.0`；AX 语义动作同样生效 |
| 危险动作清单可配置 | ✅ 真机验证：`~/.config/say-pilot/risky.json` 的 `words` / `allow` 均生效，`sender` 不误伤 |
| 多屏混合 DPI | ⚠️ 单屏真机验证（1680×1050 逻辑 / 3360×2100 像素 / scale 2.0）；负 origin 与混合 scale 仅单测覆盖 |
| 截图几何自检 | ✅ **真机发现 + 修复**：`screencapture -l` 在窗口刚改过尺寸时会把边缘一起拍进来（文本编辑 523pt：CG 直取 1046px，子进程 1106px），`scale` 被算成 2.115。原 `verify_scale` 只有 5% 相对阈值，在 1680pt 窗口上 60px 补边只造成 1.8% 偏差、会被当「非整数缩放」放行。现补一道**按像素**判据（`|像素宽 − 高向 scale × 逻辑宽| ≤ max(2px, 0.05%)`），两条一起报 |
| 安静模式（`quiet` 默认开启） | ✅ **真机验证**：后台窗口 click / type_text / key_press 均拒，且前后 `frontmost_window()` 全程未变 |
| 元素句柄生命周期 | ✅ 单测覆盖：`e*` / `v*` / `c*` 三种前缀同为 30s TTL，过期报 `STALE_ELEMENT`，句柄表按 TTL 清理 |
| 动作审计日志 | ✅ 默认落在平台缓存目录：macOS `~/Library/Caches/say-pilot/audit.jsonl`、Windows `%LOCALAPPDATA%\say-pilot\audit.jsonl`（`SAY_PILOT_HOME` 可整体覆盖）；写入前记 `attempt`，结果补记 `done`/`blocked`/`error`；`set_value`/`type_text` 的值脱敏；8MB 轮转；写入失败不影响动作；覆盖 dispatcher 与 CDP 两条通道 |
| 截图缓存清理 | ✅ TTL 600s、单次上限 20 个，只删自己产生的 `win*` 文件；`fmt` 走白名单（`png/jpeg/jpg/tiff`）；自建的 `say-pilot-*` 临时目录用后即删（三条判据同时成立才 `rmdir`，调用方给的目录不碰） |

## 快速开始

> [!IMPORTANT]
> **必须用 Python 3.14**（`/Library/Frameworks/Python.framework/Versions/3.14/bin/python3`）。
> Intel Mac 上 3.12 缺少 x86_64 的 `cryptography` wheel，会回退到 Rust 源码编译而失败。
>
> **内网 TLS 限制**：`pypi.org` / `files.pythonhosted.org` 的握手会被中断，必须走阿里云镜像。
> `cryptography` 还需锁到 `48.0.1`（该版本提供 cp311-abi3 universal2 wheel），否则会解析到只发布 sdist 的新版。
>
> MCP SDK 是 **2.x**：`FastMCP` 已更名为 `mcp.server.mcpserver.MCPServer`，代码已适配。

```bash
cd /Users/yi/IdeaProjects/say-pilot
/Library/Frameworks/Python.framework/Versions/3.14/bin/python3 -m venv .venv

# 内网 TLS 会中断，必须走阿里云镜像，且 cryptography 需锁版本
.venv/bin/pip install -i https://mirrors.aliyun.com/pypi/simple/ \
  --only-binary=:all: cryptography==48.0.1

.venv/bin/pip install -i https://mirrors.aliyun.com/pypi/simple/ \
  --only-binary=:all: pytest pyobjc-framework-ApplicationServices pyobjc-framework-Quartz mcp

# 单测（纯逻辑，不需要任何系统权限）
.venv/bin/python -m pytest -q

# 权限自检 + 窗口枚举
.venv/bin/python scripts/probe_ax.py

# 打印某个进程的压缩树
.venv/bin/python scripts/probe_ax.py --tree <pid>

# 启动 MCP Server
.venv/bin/python -m say_pilot.mcp_server
```

## 语音、快命令、第三方模型与技能/插件

这一层把三类耗时路径缩短：固定句式直接在本地解析，语音在说话停顿时提前转写，已经确定的多步动作在一次工具调用里连续执行。模型接入只依赖 OpenAI 兼容协议（Chat Completions 与 Audio Transcriptions），不要求 ChatGPT 账号登录。能力同时通过 MCP 工具、独立 CLI、Agent Skill 与 Claude Code 插件暴露。

### 快命令与批量动作

`quick(text=...)` 只接受整句匹配的固定句式。命中后直接走原有 `Dispatcher`，危险词拦截、安静模式、焦点校验与审计都保留；没命中返回 `matched: false`，不会猜测执行。

- 滚动：`向下滚动三行`、`scroll down 3`、`滚到底`、`下一页`、`上一页`
- 按键与输入：`press cmd+f`、`press 回车`、`type 你好`、`输入 你好`
- 指针处点击：`click`、`double click`、`right click`、`双击`
- 浏览器限定：`find`、`reload`、`new tab`、`close tab`、`go back`、`go forward`
- 通用快捷键：`undo`、`copy`、`paste`、`cut`、`select all`、`zoom in`、`zoom out`
- 继续滚动：上次成功滚动后 15 秒内说 `再来一次` 或 `again`；`a little more` 会把步长减半

`act_sequence` 一次顺序执行最多 50 步。每步可用 `{"text": "scroll down"}`、`{"element_id": "e3", "action": "press"}`，也可以指定窗口、角色与完整标题。默认失败即停，每步都经过原有安全检查。

已知窗口、角色和唯一标题时，可把定位、操作与复查合并。下面用 MCP 参数示意。

```text
act_sequence(steps=[{"window_id":9,"role":"Button","label":"保存","action":"press"}],
             observe_window_id=9, observe_query="已保存")
```

精确定位会实读节点，只支持 `press`、`focus`、`set_value`。重名、禁用、密码框或树不完整时拒绝操作。`snapshot` 是动作后的新节点结果，需核对预期状态。异步刷新时按需用 `wait_change` 再观察，复查失败时先确认结果，避免重复执行。模拟模型逐步请求定位、操作、复查、回答需要 4 轮，这个例子合并后只需 2 轮，实际次数取决于模型如何规划。

### 语音输入

MCP 工具 `voice_listen(max_seconds=15, language=None, execute=True)` 完成「录音 → 端点检测 → 转写 → 快命令」。转写在检测到说话中的短停顿时先开始，若后续确认句子结束且音频长度未变，就复用这份结果；如果用户继续说话则重新转写。默认 15 秒上限，范围限制为 1～60 秒。

命中快命令时直接执行并返回 `matched: true`；复杂句子返回 `needs_model: true` 和 `transcript`，由当前宿主 agent 继续规划，所以 MCP 自身不强制再配置一个模型。只做转写可传 `execute: false`。

麦克风采集需要可选的 `sounddevice`：

```bash
python -m pip install '.[voice]'
say-pilot-voice check
say-pilot-voice devices
say-pilot-voice listen --execute --language zh
say-pilot-voice listen --agent --speak
say-pilot-voice listen --file speech.wav
say-pilot-voice widget
say-pilot-voice widget --execute
```

`--file` 读取单声道 16-bit WAV，适合没有麦克风或排查转写链路。`--agent` 会把未命中快命令的文本交给任意 OpenAI 兼容模型循环；`--speak` 按 TTS 配置朗读答案（默认 macOS `say` / Windows `System.Speech`，也可走 OpenAI 兼容语音接口）。

MCP 工具 `voice_speak(text=...)` 按 TTS 配置朗读宿主准备好的回答。返回的 `tts.provider` 是配置值，`tts.engine` 是实际使用的引擎，`tts.playback` 表示播放路径。回退时可查看 `tts.fallback_reason`。「打断朗读」只停止该行的播放，`voice_speak` 返回 `ok=true`、`spoken=false`、`interrupted=true`。

悬浮面板按 `threadId` 区分会话。每行用第一句有效语音作为标题，暂停后再开始也会保留。每句转写完成后，「最新识别」立即显示文字，旁边显示发送结果。识别下一句时仍可核对上一句。同一项目下的会话还会显示各自的短编号。

「关闭会话」停止该行的监听和朗读，关闭最后一行时面板自动退出。关闭整个窗口或按 `Esc` 会停止全部会话的监听和朗读。要重新开启，请在对应会话里再次调用 `voice_auto_start`。Codex 可能保留共享的 MCP 服务进程，服务在运行不代表麦克风正在收音。`say-pilot-voice widget` 可单独启动悬浮窗。

悬浮窗和后台自动监听默认在停顿 1.1 秒后断句，单句从开口算起最长 30 秒。临近断句时如果你又开口，系统最多多等 80 毫秒，以保留下一段的起音。每句结束后转写一次，同时继续采集下一句。自动监听按录制顺序发送，后续插话不会清掉前一句。队列最多暂存 8 句，超限会报错并停止采集，未处理的语音会丢弃。静音时只在本地检测语音，转写结果中的噪声标签会被过滤。单次 `voice_listen` 仍按 800 毫秒静音断句，默认录音上限为 15 秒。

悬浮窗提供「开始监听 / 暂停监听」开关，暂停时关闭麦克风，并阻止还在转写的指令触发新动作。默认把转写复制到剪贴板，手动 `--execute` 才会把命中的本地快命令交给 `quick`。组件本身从不调用 LLM。每个会话的转写队列相互隔离。用户明确要求连续语音监听时，agent 可以循环调用 `voice_next(wait_seconds=...)` 读取当前会话队列里的下一句。转写作为工具结果进入当前会话，由宿主自己的模型继续处理。等待新语音时不会调用 LLM。

在 Codex 里用 `@say-pilot` 提及本技能就会自动进入连续语音监听：agent 第一步调用 `voice_auto_start()`，后台守护进程（`say-pilot-voice auto --thread <id>`）持续录音 → 转写，每句话用 `codex queue` 写成当前会话的一条用户消息，再用 `codex://threads/wake/<id>` 唤醒桌面端派发。消息不附加 `[语音]` 标签，默认附加语音回复提示，要求宿主先调用 `voice_speak` 朗读简短口头回答。设置 `SAY_PILOT_VOICE_REPLY_HINT = "off"` 可去掉该提示。单独说“停止监听”或“退出语音”可以结束监听。“不要停止监听”和“怎么停止监听？”不会触发退出。也可以调用 `voice_auto_stop()` 停止当前会话，用 `voice_auto_status()` 查看状态。每个会话的状态文件为 `~/.config/say-pilot/voice-auto-<session-key>.json`，日志为 `voice-auto-<session-key>.log`；队列为 `voice-inbox-<session-key>.jsonl`。守护进程随 MCP 进程退出而退出，静音时不请求 STT，也不调用 LLM。

转写端点和朗读音色放在插件自己的用户级配置文件里，不绑定 Codex，也不依赖某个 agent 的私有配置。默认路径是：

- macOS / Linux：`~/.config/say-pilot/say-pilot.conf`（Linux 设置了 `XDG_CONFIG_HOME` 时位于 `$XDG_CONFIG_HOME/say-pilot/say-pilot.conf`）
- Windows：`%APPDATA%\say-pilot\say-pilot.conf`
- 临时或用其他位置：用 `SAY_PILOT_CONFIG=/绝对路径/your.conf` 覆盖文件位置

文件扩展名是 `.conf`，内容使用标准 TOML 的顶层键值语法；字符串要加引号，空字符串表示使用默认值：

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
SAY_PILOT_VOICE_REPLY_HINT = "off"
SAY_PILOT_VOICE_FULL_DUPLEX = "auto"
```

优先级从高到低是：命令行或调用参数 → 同名环境变量 → 配置文件 → 默认值。把密钥写在用户文件里时，macOS / Linux 可执行 `chmod 600 ~/.config/say-pilot/say-pilot.conf`。

| 配置项（也可作为同名环境变量） | 作用 |
|---|---|
| `SAY_PILOT_STT_PROVIDER` | `api`（默认）、`macos_native` 或 `auto`。macOS 推荐 `auto`：优先使用系统 Speech 框架，失败时回退到下面的 OpenAI 兼容 API；Windows 使用 `api` |
| `SAY_PILOT_STT_BASE_URL` | 转写服务根地址，通常带 `/v1` |
| `SAY_PILOT_STT_API_KEY` | 云端转写密钥；本地 whisper.cpp 可不填 |
| `SAY_PILOT_STT_MODEL` | 转写模型名，默认 `whisper-1` |
| `SAY_PILOT_STT_LANGUAGE` | `zh`、`en` 等语言代码；留空自动识别 |
| `SAY_PILOT_TTS_PROVIDER` | `system`（默认，本机 `say` / `System.Speech`）、`api`（OpenAI 兼容 `POST {BASE_URL}/audio/speech`）或 `auto`（本机优先，只有播放前合成或启动失败才尝试 API。已开始播放、已提交全双工请求、播放超时或被打断后不重播） |
| `SAY_PILOT_TTS_VOICE` | 系统 TTS 音色名；留空使用操作系统默认音色。`provider = "api"` 且未设置 `SAY_PILOT_TTS_API_VOICE` 时，也作为 API 音色 |
| `SAY_PILOT_TTS_API_VOICE` | API 音色名，默认 `alloy`；`auto` 回退到 API 时优先用它，避免把系统音色名（如 `Tingting`）发给第三方接口 |
| `SAY_PILOT_TTS_BASE_URL` | API TTS 服务根地址，默认 `https://api.openai.com/v1`，通常带 `/v1`；请求发往 `{BASE_URL}/audio/speech` |
| `SAY_PILOT_TTS_MODEL` | API 语音模型名，默认 `tts-1` |
| `SAY_PILOT_TTS_API_KEY` | API TTS 密钥；本地兼容服务可不填，云端按需填写。只以 `Bearer` 头发送，不会出现在日志与检查输出中 |
| `SAY_PILOT_VOICE_REPLY_HINT` | 是否在语音转写末尾附加“先调用 `voice_speak`”提示；`on` 开启，`off` 关闭。关闭后仍可直接调用 `voice_speak` |
| `SAY_PILOT_VOICE_FULL_DUPLEX` | macOS 全双工语音开关：`auto`（默认）或 `on` 启用；`off` 回退旧的 `say/afplay` 与 `sounddevice` 链路。非 macOS 始终关闭 |

语音输入和朗读可以分别配置。例如，使用 macOS 原生识别时，可以把 `SAY_PILOT_TTS_PROVIDER` 设为 `api`，再配置表中的服务地址、模型、音色和密钥。API 合成只发送待朗读的文本和合成参数，按服务商规则计费。macOS 全双工监听可用时，系统 `say -o` 生成的 AIFF 和 API 返回的 WAV 都交给同一台 `AVAudioEngine` 播放。没有可用监听器时，macOS 直接调用 `say` 或 `afplay`，Windows 使用 `System.Speech` 或 `SoundPlayer`。

macOS 默认尝试全双工。首次启动需要 Xcode Command Line Tools 的 `clang` 编译 `macos_audio_helper.m`，并需要为 SayPilot Audio Helper 授予麦克风权限。引擎开启系统回声消除，关闭自动增益，保持系统输入和输出音量不变。

如果你说到一半时播报开始，系统会保留已录的部分和紧接着的尾音。检测器结合 WebRTC VAD、基音和音量变化判断插话，默认要求最近 9 帧中至少有 8 帧有效人声，每帧 20 毫秒。单频提示音和短促噪声会被过滤。播完后还有 400 毫秒的回声保护，期间确认的短指令也会进入转写。手动点击「打断朗读」只停声音，语音插话还会取消同会话内正在执行的旧操作。

用 `voice_auto_status()` 查看 `full_duplex` 和 `full_duplex_error`。编译或授权失败、设备配置变化、采集缓冲区溢出或连续约 3 秒没有音频数据时，会尝试回退普通录音。普通录音在实际播放和尾音期间暂停，等待本机或 API 合成时仍能收音。恢复全双工需排除原因并重启监听。命令行可用同一个 `--thread <id>` 启动 `auto`、查询 `auto-status` 或执行 `auto-stop`。

macOS 的 `macos_native` / `auto` 通过系统 `Speech.framework` 转写，不依赖 ChatGPT 账号或第三方 API Key。首次使用会把包内的 Objective-C 辅助程序编译到 `~/.config/say-pilot/macos-speech-helper/say-pilot-speech-helper.app`（需要 Xcode Command Line Tools 中的 `clang`），并请求一次“语音识别”权限；授权后该独立 helper 会复用同一个 bundle identifier。系统 Speech 是否使用离线模型取决于本机语言资源，资源不完整时由系统服务处理；原生识别失败会自动回退到 `SAY_PILOT_STT_BASE_URL` 配置的 OpenAI 兼容接口。`say-pilot-voice check` 的 `stt_native` 字段会显示 helper 路径、授权状态与语言支持。

换机器或想提前确认时，可以直接预编译 helper 并查看授权，不用等第一句话触发：

```bash
say-pilot-voice native-build --language zh
```

它把辅助程序编译到上述缓存目录并输出 `ok`、`helper`、`authorization`、`language_supported`；编译失败时按提示装好 Xcode Command Line Tools，或把 `SAY_PILOT_STT_PROVIDER` 设为 `api` 走兼容接口。

这份配置只负责 STT 与 TTS。模型推理使用宿主 agent 自己的模型：`voice_listen` 没命中快命令时返回 `transcript` 和 `needs_model: true`，由宿主继续规划，不需要给插件再配置一套 LLM。

### 独立命令行模型循环（可选）

在宿主 agent 中运行技能时不需要本节配置。`say-pilot-agent` 与 `voice listen --agent` 是脱离宿主 agent、直接在终端运行的可选循环，只要求模型服务实现 `POST {base_url}/chat/completions` 并支持 function calling。OpenAI、DeepSeek、通义千问 DashScope 兼容模式、Moonshot/Kimi、OpenRouter、SiliconFlow、本地 Ollama、LM Studio 或 vLLM 都使用同一套环境变量，**不读取 `say-pilot.conf`**。

```bash
export SAY_PILOT_LLM_BASE_URL="https://api.deepseek.com/v1"
export SAY_PILOT_LLM_API_KEY="sk-..."
export SAY_PILOT_LLM_MODEL="deepseek-chat"

say-pilot-agent --check
say-pilot-agent --text "在浏览器里打开搜索并查找今天北京的天气"
```

也可以直接使用本地模型，例如把 `SAY_PILOT_LLM_BASE_URL` 设为 `http://127.0.0.1:11434/v1`，此时不填 key 也能发请求。其余常用地址包括 DashScope 兼容模式 `https://dashscope.aliyuncs.com/compatible-mode/v1`、Moonshot `https://api.moonshot.cn/v1`、OpenRouter `https://openrouter.ai/api/v1`；具体模型名和可用性以服务商当前文档为准。这里的模型密钥只从环境变量读取，属于终端 CLI 自己的配置，不写进插件配置文件；`--check` 只报告 `api_key_set`，不会打印值。

| 环境变量 | 默认值 / 说明 |
|---|---|
| `SAY_PILOT_LLM_BASE_URL` | `https://api.openai.com/v1`；指向其他服务时改成其 OpenAI 兼容地址 |
| `SAY_PILOT_LLM_API_KEY` | 第三方 API Key；不设置时回退读取 `OPENAI_API_KEY` |
| `SAY_PILOT_LLM_MODEL` | `gpt-4o-mini`；第三方服务通常要改成其模型名 |
| `SAY_PILOT_LLM_TIMEOUT_S` | `120` 秒 |
| `SAY_PILOT_LLM_VISION` | 独立 Agent 默认允许把截图发给配置的模型；设为 `0` 可关闭。模型需支持 Chat Completions 的 `image_url` |
| `SAY_PILOT_MODEL_ROUND_MS` | 可选，覆盖单次模型请求预计总耗时。独立 Agent 使用本次任务已完成请求的平均耗时，MCP 无宿主计时时默认估算 700 毫秒 |
| `SAY_PILOT_IMAGE_TOKENS` | 可选，用实际供应商的单图 Token 预算覆盖分块估算。另计图片坐标说明 |

Agent 先尝试 `quick`，命中就不请求模型；未命中才进入默认最多 12 轮的模型循环。模型可调用 `list_windows`、`get_ui_tree`、`act`、`quick`、`act_sequence` 与 `wait_change`。`allow_risky` 不在工具参数白名单里，即使模型传了也会被拒绝，执行层固定为不自动放行危险动作；单次工具结果超过 12000 字符会截断并提示收窄查询。

独立 Agent 在启用图片后还可调用 `register_points`。图片只随下一次模型请求发送，后续请求保留文字结果。上述两个成本参数在 MCP 服务和独立 Agent 进程中都可设置。

独立 Agent 的 `model_calls` 包含失败的请求，`model_ms` 记录每轮从发出到收到完整响应的耗时，包含网络与等待首字的时间。`model_usage` 按轮列出服务商返回的输入、输出和总 Token 数，未上报的轮次会省略。工具耗时和观察方式见 `tool_calls`。MCP 外部宿主负责统计自己的模型请求。

### 技能与插件：任意 agent 装上就能用

`skills/say-pilot/SKILL.md` 是标准 Agent Skills 包，告诉宿主「先快后慢」的调用顺序、何时用视觉兜底、语音如何进行、错误如何恢复。它驱动 MCP 工具，任务规划使用宿主 agent 自己的模型；`say-pilot-agent` 只是可选的独立终端入口，不作为技能绕过宿主模型的回退路径。

仓库还提供 Claude Code 插件布局：`.claude-plugin/plugin.json`、`.claude-plugin/marketplace.json`、`.mcp.json` 与根目录 `skills/`。先把 Python 包装好并确保 `say-pilot`、`say-pilot-agent`、`say-pilot-voice` 在 `PATH` 中：

```bash
python -m pip install .
python scripts/install_skill.py --dry-run
python scripts/install_skill.py --all
python scripts/install_skill.py --print-mcp
python scripts/install_skill.py --register-mcp
```

`install_skill.py` 默认探测已有的 `~/.claude`、`~/.codex`、`~/.agents`，把技能复制到对应 `skills/say-pilot`；`--register-mcp` 会在本机存在 `claude` / `codex` 命令时注册用户级 MCP。也可以手动添加 MCP：

```bash
claude mcp add --scope user say-pilot -- say-pilot
codex mcp add say-pilot -- say-pilot
```

通用 MCP 客户端配置为 `{"mcpServers":{"say-pilot":{"command":"say-pilot","args":[]}}}`。Claude Code 可以把本仓库当本地插件市场：`/plugin marketplace add /绝对路径/say-pilot`，再执行 `/plugin install say-pilot@say-pilot-local`。本仓库提供标准插件清单；不同客户端版本的实际安装命令以其 `/plugin help` 为准。

Codex 的插件布局也在仓库根目录：`.codex-plugin/plugin.json`、`.agents/plugins/marketplace.json`、`.mcp.json` 与 `skills/`。把仓库克隆到本地后，可以直接当插件市场安装：

```bash
codex plugin marketplace add /绝对路径/say-pilot
codex plugin list
codex plugin add say-pilot@say-pilot
```

如果之前用 `codex mcp add` 手动注册过 MCP 服务（例如 `say-pilot`），先 `codex mcp remove say-pilot` 掉它再装插件，避免两套 MCP 服务同时存在。装完插件后 Codex 会按 `.mcp.json` 以 `say-pilot` 为服务名启动 `say-pilot` 并加载 `skills/say-pilot/SKILL.md`。其他具备 Agent Skills 的宿主只要复制 `skills/say-pilot` 目录（或运行 `python scripts/install_skill.py`）即可作为技能使用。

插件、技能与 MCP 服务统一使用 `say-pilot` 这个名字，与 Codex 自带的内置 Computer Use 插件区分开，两者可以同时安装。Python 包提供的可执行命令为 `say-pilot`、`say-pilot-agent`、`say-pilot-voice`。

### 借鉴与验证边界

[freefall](https://github.com/walidboulanouar/freefall) 的启发是固定句式不进模型、说话中提前转写、模型选择与桌面执行解耦；[opensky](https://github.com/saadkamal/opensky) 的启发是语音停顿处先转写、未命中就继续让模型规划、本地 whisper.cpp 端点与 15 秒内的滚动续作。两者均为 MIT 项目；这里按当前 Python 架构重新实现思路，没有复制其应用代码。

本轮仍未迁移 Electron/Swift 桌面壳、常驻屏幕流、图形审批界面、workflow 录制或随包分发的语音模型。快命令能省去模型往返，批量调用能减少工具往返，提前转写能缩短句尾等待。仓库尚无统一硬件环境下的延迟基准。

自动化测试覆盖模拟音频、原生缓冲区、播放完成回调、会话隔离和协作式取消。默认确认插话至少需要 160 毫秒的有效人声。扬声器外放时的回声、真人插话到停声的总延迟，以及不同麦克风和耳机组合的表现都需要在目标设备实测。插话会取消内置 Agent 正在等待的模型请求，但断开连接不保证服务端停止计算。已发出的键鼠事件无法撤回，MCP 也无法强制终止外部宿主的推理。验证范围见 [DESIGN.md §16](./DESIGN.md)。

## 需要的系统授权

> [!IMPORTANT]
> TCC 授权绑定**二进制路径**。更换 Python 解释器、重建 venv、升级依赖都可能重置授权。

1. **辅助功能**（AX 树读写、事件注入）— 当前状态：**已授予**（2026-12-11 验证通过）
   - 系统设置 → 隐私与安全性 → 辅助功能 → 添加 `.venv/bin/python`
2. **屏幕录制**（窗口截图）— 当前状态：**已授予**

MCP 与独立 Agent 的观察入口在辅助功能无权限、树为空或查询无匹配时返回相应错误或提示。需要看图时可显式请求 `force_vision=true`，仍需屏幕录制权限。Python 底层 `SayPilot.get_ui_tree` 为兼容旧调用保留原结构与自动降级行为。新代码可用 `SayPilot.observe`。

### 按需选择节点或截图

MCP 的 `get_ui_tree` 默认返回缩进文本 `tree`，保留编号、角色、文字、状态和动作。`compact=false` 返回含坐标的 `roots`。浏览器整窗优先使用可用的 CDP，局部区域使用 AX 或 UIA 的窗口坐标。知道要找什么时优先传 `query`，即使匹配为空也保留查询结果。

```text
get_ui_tree(window_id=9, query="role=button label=保存")
get_ui_tree(window_id=9, region=[0,0,320,160], for_action=false)
get_ui_tree(window_id=9, region=[0,0,320,160], force_vision=true, max_dimension=480)
get_ui_tree(window_id=9, strategy="tree", refresh=true)
```

`region` 用窗口左上角为原点，依次给出逻辑坐标 x、y、宽和高。节点按中心点过滤。图片在本地裁剪后编码，越界或裁剪失败不会改发整窗。看颜色、图标、画布时可直接指定 `force_vision=true`。MCP 直接返回图片和 `coordinate_system`，无需重复调用 `screenshot`。观察入口默认限制长边 1280 像素，0 表示原图。实际大小以 `pixel_size` 为准，Windows GDI 暂不缩放。

MCP 默认 `balanced`，无查询的复杂界面可能返回图片。需要严格只取节点时传 `strategy="tree"`。只阅读时传 `for_action=false`，准备操作时保留默认值。如果节点已有可执行动作，用图片定位通常还要登记坐标，估算时为此多算一次模型请求。独立 Agent 在节点正文超过单次工具返回上限时，也为收窄查询预留一轮。选择过程在本地完成，无需另问模型。

| 策略 | 每节约 1 个输入 Token 愿意多等的毫秒数 |
|---|---:|
| `speed` | 0.04 |
| `balanced` | 0.2 |
| `economy` | 0.8 |

两种方案都按「剩余采集耗时 + 输入 Token × 权重 + 额外请求数 × 一轮请求耗时」比较。图片的估算值低于节点方案的 80% 才切换。首次已花的取树时间不重复计入。固定区域可参考最近 10 秒同窗口、同预算的样本，在快照不可复用时跳过慢采集。已知变化会使样本失效。已发现密码框或截断的节点结果不自动切图。敏感界面请始终用 `strategy="tree"`。

`observe_ms` 是本次本地观察耗时。`estimate` 只在比较两种方式时提供，文本按 UTF-8 每 3 字节约 1 Token 加 60 估算。图片按 macOS 2 倍、Windows 1 倍预估像素，每个 32 × 32 像素分块按 1.5 Token 加总，另加 180 表示元数据，缺少截图耗时样本时按 120 毫秒估算。这些是可校准的选择依据，实际计费以模型服务为准。

> [!NOTE]
> 坐标登记后仍由执行层校验。普通窗口越界点会进入 `rejected` 列表。使用原图编号时，任一点超出图像范围都会拒绝整批登记，请核对原图尺寸。

> [!TIP]
> 坐标默认按**全局逻辑坐标**给（与 `list_windows` 的 bounds 同系，无需理解 Retina 缩放）。
> 按图内像素登记时传 `register_points(window_id=9, capture_id="img1", pixel=true, points=[...])`，使用实际返回的编号。原图的坐标信息最多保留 30 秒和最近 8 张，局部图必须带编号。随后可对 `v*` 执行 `act`。

## Windows 语义通道（UIA）

Windows 没有 AX，但有 **UI Automation**。它与 AX 同级，不是「视觉通道的补丁」：
`get_ui_tree` 在 `can_uia()` 为真时直接返回 `channel="uia"` 的树，`e*` 编号可直接
`act(id, 'press')`，全程纯 IPC——**不产生输入事件，也不要求窗口在前台**。

为什么用 PowerShell 桥接而不是 Python COM：UIAutomation 的 COM 接口没有可 `Dispatch` 的
CoClass 字符串（pywin32 报「无效的类字符串」），手写 vtable 要维护整套接口定义；
系统自带的 Windows PowerShell 5.1 已封装 `System.Windows.Automation`，零新增依赖。
代价是每次动作都要重起一次桥接进程（冷启动 200~400ms），因为 `AutomationElement` 是
COM 对象，不能跨进程持有。

### 踩到的坑（均已写入单测）

| 现象 | 根因 | 处理 |
|---|---|---|
| 树是扁平的，`e*` 编号全指到第一个控件 | `FindAll(Descendants)` 不返回父子关系 | 改用 `ControlViewWalker` 前序 DFS，每项输出 `depth`；`tree.build` 用 `levels` 列表还层级，`flat` 与输入等长同序 |
| 复选框、标签页报「元素不支持该模式」 | 只试了 `InvokePattern` | `press` 依次 try Invoke → Toggle → SelectionItem，并在 `detail` 里回报实际命中的模式 |
| 换语言后按 label 找不到控件 | `label` 是本地化文本（中文「八」/ 英文「Eight」） | 定位键用 `AutomationId`，无 ID 才回退 `Name`；两边都空就报 `STALE_ELEMENT`，不拿 label 顶上（同名控件会点错且不报错） |
| WinForms 控件整片消失 | 它们暴露为 `ControlType.Pane`，被当成布局容器折叠了 | 只有「既无 AutomationId 又无 Name」的 Pane 才折叠 |
| UIA 动作失败后报「动作 click 需要前台」 | 降级链把 `press` 换成 `click` 后才过闸门 | 闸门判断前置到换名之前，错误消息保留原动作名 |
| `type_text` 把明文打进另一个输入框且不报错 | 注入的是全局键盘事件，落点是**当前焦点控件**而不是 `element_id`；窗口在前台也证明不了焦点位置 | 注入前先读一次 UIA `FocusedElement`：焦点控件 ≠ 目标 → `RISKY_BLOCKED`；不在本窗口 → `RISKY_BLOCKED`；不是 Edit/Document 或只读 → `ACTION_UNSUPPORTED`；焦点完全查不出且窗口内有多个可编辑控件 → `UNRESOLVABLE`。`quiet=false` 也不放行 |
| `json.loads` 报 `Unexpected UTF-8 BOM` | PowerShell 5.1 的 `Set-Content -Encoding UTF8` 会写 BOM | 读的时候用 `utf-8-sig` |

### 语义滚动（`scroll` → `ScrollPattern`）

Windows 的滚动原先只有鼠标注入一条路，而注入要求前台。现在 UIA 目标上 `scroll` 走
`ScrollPattern`，参数语法与坐标通道完全一致（`down`/`up`/`left`/`right`、`方向:格数`），
因为它复用同一个 `parse_scroll`——换通道不该换写法。

```python
act("e12", "scroll", value="down:3")   # 纯 IPC，不动前台、不抢焦点
```

`|格数| >= 3` 走 `ScrollLarge`，否则 `ScrollSmall`（UIA 只提供两档，没有像素级增量）。

| 现象 | 根因 | 处理 |
|---|---|---|
| 树里几乎所有容器都挂上 `scroll`，一发就报不支持 | 静态容器也暴露 `ScrollPattern`，只是自报 `VerticallyScrollable=false` | `actions` 只在**实测可滚**时才加 `scroll`，不按 Pattern 是否存在判断 |
| 滚到边界返回成功，实际一动不动 | `Scroll()` 到边界不抛异常，只是不动作 | 滚完回读 `VerticalScrollPercent`，没变就是 `AT_EDGE`，不报成功 |
| 调用方拿到「不支持」就去换目标或降级滚轮，白折腾 | 边界被报成 `ACTION_UNSUPPORTED` | `AT_EDGE` 是独立错误码：终态结论，不重试也不降级 |
| 自绘列表 `VerticalScrollPercent` 恒为 `-1` | 控件不报进度 | 回读不到时既不说成功也不说失败：`ok=true` + `uncertain=true` + `percent_known=false`，附一句「位移无法回读验证」 |

`quiet=true` 时语义滚动失败**不静默降级**成滚轮注入，错误里直接给出 `quiet=false` 这条路；
`AT_EDGE` 在任何 `quiet` 取值下都不降级——降级也只会把边界再撞一次。

## 真实 AX 采集里踩到的坑（已修复，均写入单测）

| 现象 | 根因 | 处理 |
|---|---|---|
| 采集必崩 `AttributeError: AX` | `Channel` 是 `Literal` 类型别名，`Channel.AX` 会去 `typing` 里取属性 | 统一用字符串 `"ax"` |
| 树里 224 个 MenuItem 淹没 UI | 菜单栏在应用根节点的 `AXChildren` 里和窗口并列 | 用根节点 `AXMenuBar` 属性比对身份后整棵跳过 |
| 表格 Cell 全无名、被当空叶子丢弃 | Cell 无 title，文本在子节点 | Cell/Row 无 label 时折叠子节点文本 |
| 访达全量采集 11s（活动监视器 43s） | 多窗口 + 表格复用元素导致重复展开 | 按 `window_id` 只采集目标窗口（`AXWindowNumber` 或 `AXPosition/AXSize` 精确匹配） |
| `AXActions` 永远是 None | 它不是可读属性 | 改用 `AXUIElementCopyActionNames` |
| `press` 降到坐标层报「不支持 press」 | 语义动作在坐标层没有原语 | 显式 `COORD_FALLBACK` 映射为 `click` |
| 降级后 `degraded=false` | 标记打在 AX 中间结果上，被坐标层新结果覆盖 | 标记最终结果 |
| 标题栏按钮全是无名节点 | 关闭/最小化/全屏按钮没有 title/description | 有 `AXPress` 的无名交互控件保留，label 用真实角色名兜底 |
| 单窗口 50+ 个滚动条节点 | `AXScrollBar` 及其 4 个子按钮都没有名字 | 按 `AXSubrole` 整棵剔除（滚动请用页面级语义动作） |
| 按 pid 采集给到幽灵窗口 | 应用最小化后 CG 仍上报窗口，AX 侧却已无对应窗口 | `AXWindows` 为空 → 标记 `ghost_window` 退回全应用采集并提示；非空则报错 |
| 文本区 press 降级报 OUT_OF_BOUNDS | TextArea 的 AX 边界是**整篇文档**（y=-156 高 3666，窗口仅 418） | `focus` 改为投影成 `activate`（AXRaise，无坐标）；`set_value` 直接拒绝并提示用 `type_text` |
| 模型按 `actions` 发 `set_value` 却报不支持 | `set_value` **不是 AX 动作名**，`AXUIElementCopyActionNames` 永远查不出来 | 只对文本类角色额外探一次 `AXUIElementIsAttributeSettable`；密码框不探也不报 |

> [!NOTE]
> `AXWindowNumber`（CGWindowID）在 macOS 13+ 实测**经常返回 nil**，只能当快速命中用；
> 主匹配策略是按 `AXPosition/AXSize` 与 `CGWindowBounds` 精确比对，不能"取第一个窗口"。

## 已验证的真机数据

```text
窗口: 文本编辑 (pid 63884)
逻辑 bounds: (177, 73) 646x418
截图像素:    1292 x 836
scale:       2.0        ← Retina 2x 正确反推
scale 自检:  通过（宽向与高向一致）
像素(200,100) → 逻辑(277,123)   ← 换算正确
```

```text
坐标注入 / 拖拽与置前（2026-12-12，文本编辑 pid 1901）

drag（TextArea e1，窗口 754，前台）
  value="290.0,111.0" → ok, channel=vision, 305ms
  detail="drag (470.0, 269.0) -> (290.0, 111.0)"
  回读 AXSelectedText：从 '' → 非空（跨 2 行，约 90 字符）
  → 确实是一次拖拽选区，不是单击
  越界三条均拒绝：终点 (2000,300) → OUT_OF_BOUNDS（不在显示器上）
                  终点 (470,20)   → OUT_OF_BOUNDS（偏出窗口 754）
                  value="470"     → ACTION_UNSUPPORTED（格式无效）

activate 成功路径（同应用两个文本编辑窗口，782 在前 / 754 在后）
  act(e0,'activate') → ok, 13.1ms, detail="AXRaise e0"
  z-order [782, 754] → [754, 782]   → AXRaise 真的置前了
  前台应用全程不变（仍为文本编辑），符合「不切前台」的设计

activate 失败路径（文本编辑的 AXHelpTag，实测 AXRaise→-25206 / AXFocused→-25205）
  改造前：ok=true, detail="AXRaise e3"   ← 什么都没发生却报成功（已修）
  改造后：NOT_QUIET_CAPABLE
          元素 e3 无法通过 AXRaise/AXFocused 置前，安静模式下不允许退化为鼠标点击
          （AX focus 失败，已降级为 activate（元素 e3））

AX 语义 increment / decrement（系统设置 pid 17396，声音页）
  输出音量滑块 AXMinValue=0.0 AXMaxValue=1.0
  0.3125 → increment → 0.4125 → increment → 0.5125 → decrement → 0.4125
  每次 4~20ms，channel=ax，degraded=false
  边界滑块（值已 1.0）上 increment 同样返回 ok 但值不变 —— 宿主侧无变化，不是工具说谎

AX 语义 set_value（同一个滑块）
  act(e130,'set_value',value='0.75') → uncertain=true，值仍 0.4125
  → 滑块不接 AXValue 赋值；与「写后回读」一致：不重试，如实报不确定
```

```text
AX 采集（2026-12-11，按窗口，已做噪声裁剪）
文本编辑 / config.toml   5 节点    ~130ms   （滚动条+标题栏幽灵按钮已剔除）
备忘录   / 备忘录        100 节点  ~215ms
访达     / 两个窗口      1609 节点 ~31s    ← 纯 IPC 按节点数线性增长，不是噪声
活动监视器 / 全量        3000 节点 48s      ← MAX_NODES 截断，按窗口采集后不再触发
Chrome   / 单窗口        24 节点   94ms     ← 网页区域 5572 元素已停爬（修复前 4236ms）

AX 语义动作
访达「返回」按钮 → AXPress    → ok, channel=ax, 6.5ms, 窗口标题随之变化
备忘录搜索框     → set_value → ok, channel=ax, 7.2ms, 读回 value 一致
文本编辑 TextArea → set_value → ok, channel=ax, 4.9ms（整篇文档被替换，注意破坏性）
文本编辑 TextArea → press(不可用) → 降级 click → OUT_OF_BOUNDS + 正确 hint
```

```text
视觉兜底（2026-12-11，Chrome 窗口 360 / pid 9380，1680x1025 逻辑 / 3360x2050 像素）
get_ui_tree(force_vision=true)  → channel=vision, scale=2.0, 含 capture + coordinate_system
register_points  → v0 role=Button bounds={288,313,24,24}；越界点进 rejected(OUT_OF_BOUNDS)
act('v0','click') 非前台  → NOT_QUIET_CAPABLE + hint（安静模式默认生效）
act('v0','click') 前台    → ok, channel=vision, 99.4ms, injected_point=(11, 1039)
```

> [!WARNING]
> `set_value` 对文本编辑类元素是**整体替换**（AXValue 赋值），不是在光标处插入。
> 只想插入文本请用 `type_text`（剪贴板粘贴）；只想聚焦请用 `focus`。

## 只看你要找的东西（`get_ui_tree(query=...)`）

一棵几百节点的树塞进上下文很贵，而调用方通常只关心一两个控件。`query` 在服务端先把树裁到相关部分：

```python
get_ui_tree(window_id=360, query="save")                  # 自由词，大小写无关子串
get_ui_tree(window_id=360, query="role=button label=close")  # 字段限定，多个即 AND
get_ui_tree(window_id=360, query='label="scroll down"')    # 值带空格用引号/方括号包裹
```

字段可用 `role` / `label` / `value` / `id` / `subrole`；`role` 同时接受标准化角色（`BUTTON`）与原始 AX 角色（`AXButton`）。不支持正则。

筛选同一快照时保留原有 `e*` 编号，`node_count` 仍表示采集的节点总数。AX 和 UIA 没有命中时会附上 `note` 给出查询建议。

首次 `query` 仍需采集节点，后续可在同一份快照中改查其他控件。macOS 仅复用最近一个窗口的 AX 快照，最多 2 秒。界面通知、动作、窗口或采集预算变化、切换会话、超时都会触发重读。无法订阅时每次实读，UIA 和 CDP 也每次实读。看 `cached` 和 `revision` 可判断是否复用，`refresh=true` 可强制重读。CDP 只筛选一层，显式请求图片时会提示 `query_ignored`。

## 控制返回体积（`max_nodes` / `max_depth` / `text_limit`）

`query` 挑内容，预算参数限体积。三个都是**硬上限**，不传时用各通道历史默认值：

```python
get_ui_tree(window_id=360, max_nodes=200)        # 只回前 200 个节点
get_ui_tree(window_id=360, max_depth=6)          # 只回 6 层
get_ui_tree(window_id=360, text_limit=120)       # 单字段文本截到 120 字符
```

| 参数 | AX 默认 | UIA 默认 | 说明 |
|---|---|---|---|
| `max_nodes` | 3000 | 4000 | 输出节点数上限 |
| `max_depth` | 40 | 不单独限（受节点数约束） | 相对采集根的层数 |
| `text_limit` | 不截断 | 1000 | 单字段文本长度；截断带 `……(truncated, N chars)` 后缀 |

默认值不同是刻意的：两条通道各自的历史行为不同，把任何一个对齐到另一个都会让老调用方的输出突变。
被裁时结果里除 `truncated=true` 还带 `truncated_reason`（`max_nodes=3000 已满` / `max_depth=40 已满`）——
按它调那一个参数，不要两个一起盲试。

> [!IMPORTANT]
> 收紧预算可以控制返回体积，但首次采集仍可能较慢。优先指定窗口，复用快照时保持采集预算一致。

## 只有 pid 时怎么拿到 window_id

`windows.py` 提供三个入口，纯 CG 层实现，不依赖 AX 权限：

```python
list_windows_by_pid(pid)        # 该应用所有可见窗口，z-order 天然前台优先
frontmost_window_of_pid(pid)    # 最靠前的可见窗口；没有则 None
resolve_window(pid=..., window_id=...)  # 二选一收敛成确定窗口，都没有就带详情报错
```

`get_ui_tree` 只给 `pid` 时会自动收敛到该应用最靠前的窗口再走**按窗口采集**快路径，
实测活动监视器从 43s 降到百毫秒级。收敛不到时退回全量采集，并在 `guidance` 里提示。

> [!NOTE]
> 为什么之前「按 pid 查不到访达的 window」：访达前台只有一个 `kCGWindowLayer = -2147483603`
> 的桌面背景窗口，其它候选是 24px 高的菜单栏条和 1px 的焦点代理窗口。
> 现在 `windows.py` 只放行 layer 0~8（含浮动面板层）、且尺寸 > 60px 的窗口，
> 桌面背景与代理窗口一律排除。

## 一个已修复的陷阱：屏幕录制权限的误判

`screencapture` 在**未授权**时依然会输出数 MB 的图片（只含桌面壁纸），因此"文件存在且体积正常"不能作为已授权判据。

实现中的处理顺序：

1. 首选 `CGPreflightScreenCaptureAccess()`（权威 API）
2. 回退到"全屏截图 + `sips` 降采样 16×16 → 统计亮度方差"的启发式判断

## 浏览器页面通道（CDP）

网页在 AX 里就是一整块 `AXWebArea`（Windows 的 UIA 里是一个 `Document` 节点），标签页内部的
按钮/链接全都读不到。所以浏览器窗口走 **Chrome DevTools Protocol** 作为第三条通道，
优先级 `cdp > uia > ax > vision`。

**前提**：浏览器必须以调试端口启动（现成实例不行）：

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 --user-data-dir=/tmp/cu-cdp-profile
```

服务端会扫 `9222~9225`，并**同时探测 IPv4 与 IPv6 回环**——Chrome 实际只监听
`[::1]`，且 WebSocket 握手的 `Host` 头对 IPv6 必须带方括号。端口不通就静默退回 AX，
不会让 `get_ui_tree` 失败。

CDP 节点的 ID 前缀是 `c*`（区别于 AX 的 `e*` 与视觉的 `v*`）。`act('c0','click')` 走
`DOM.resolveNode` + `Runtime.callFunctionOn` 在页面内点击——**不产生系统级鼠标事件**，
因此不受「前台窗口」约束；代价是它绕过了 dispatcher 的四道注入校验（那四道保护的是
「往屏幕某像素点投事件」，而 DOM 动作不投事件、不涉及坐标）。

三个容易踩的点：

- **`focus` 不等于 `click`**。`act('c0','focus')` 只调 `this.focus()`，不可聚焦时报
  `ACTION_UNSUPPORTED`，**不会**退化成点一下——focus 与 click 副作用不同（后者可能提交表单 / 跳转）。
- **`c*` 绑定标签页**。`backendNodeId` 只在所属页面内有效，多标签页时按 `target_id` 精确匹配；
  页面已关报 `WINDOW_NOT_FOUND`，无法唯一确定时报 `UNRESOLVABLE` 而**不猜第一个**。
- **`c*` 同样 30 秒过期**。DOM 句柄绕过 resolver，TTL 在 `_cdp_act` 单独判；
  过期报 `STALE_ELEMENT`，而不是拿旧句柄去点（可能命中已被重建复用的节点且不报错）。

**节点 `actions` 是推断出来的**：CDP 的 `Accessibility.getFullAXTree` 属性集里没有动作名（既无 `clickable` 也无 `AXUIElementCopyActionNames` 的等价物），只有 `focusable` / `disabled` / `readonly` 这类状态位，所以只能按「角色 + 属性」推断：按住按钮/复选框/链接/标签页等角色报 `press`，`focusable` 为真报 `focus`，文本类角色且非只读报 `type_text`。`disabled` 控件一个都不报。三条刻意不报：`set_value`（`_CDP_ACTIONS` 里没有它，调了必被拒）、`click`（坐标注入动作名，不走本通道）、`<select>` 的 `type_text`（设 value 对原生下拉只改到不可见字段）。因此 `has_action` 与 `actions` 同源，不再单看 `focusable`——可聚焦不等于 `act` 有事可做。

## 坐标注入动作面（`right_click` / `double_click` / `middle_click` / `triple_click` / `scroll` / `drag` / 多修饰键）

语义动作（`press` / `set_value` / `focus` / `activate` …）走 AX 或 CDP；下面这组是**坐标注入**动作，
需要目标窗口在前台（dispatcher 统一校验）：

```python
act("v3", "right_click")             # 右键（弹上下文菜单）
act("v3", "double_click")            # 双击（选词 / 打开项）
act("v3", "triple_click")            # 三击（选中整段 / 整行）
act("v3", "middle_click")            # 中键（浏览器新标签页打开）
act("v3", "scroll", value="down")    # 方向简写
act("v3", "scroll", value="up:3")    # 方向:格数，格数 = 一次 scroll() 调用
act("v3", "drag", value="800,420")   # 从元素中心拖到全局逻辑坐标 (800,420)
act("e12", "key_press", value="cmd+shift+t")   # 多修饰键，按 + 连接
act("e12", "key_press", value="cmd++=")        # 字面加号：连续 ++ 之间的空段算一个 +
```

滚动的 `value` 支持 `up` / `down` / `left` / `right` 或 `方向:格数`（如 `down:5`），缺省为 `down`。

`triple_click` 与 `double_click` 共用一条事件序列，只差 `kCGMouseEventClickState` 递到 3 还是 2。
两者**不能**用「连续两次 `click`」替代：宿主靠 `clickState` 区分连击，两次独立单击只会得到两个 `1`。
真机实测（CGEventTap 被动监听事件流）：三击的 `clickCount` 曲线是 `1,2,3`，中键以
`OtherMouseDown/Up` 到达且 `buttonNumber == 2`，不混入任何左键事件。

中键**不能**靠「左键事件 + 改 `buttonNumber`」实现：`CGEventCreateMouseEvent` 会把按钮号写进去，
但事件类型仍是 `kCGEventLeftMouseDown`，系统按类型派发，应用侧收到的就是一次主键点击。
所以中键走 `kCGEventOtherMouseDown/Up` + `kCGMouseButtonCenter`。按钮名做白名单校验——
早期实现是「不是 left 就当 right」，拼错一个字母会默默变成右键并弹出菜单。

`middle_click` 与 `triple_click` **只在坐标通道实现**。CDP 侧派发不出浏览器的原生中键语义
（新标签页打开）与三击语义，传 `c*` 会被明确拒绝并提示改用 `window_id` 走坐标注入。

`drag` 的 `value` 只接受 `"x,y"` 全局逻辑坐标（与 `list_windows` 的 bounds 同系），不提供相对位移：
拖拽的语义是「从 A 拉到 B」，相对量会随元素尺寸变化指向意外位置，且无法用 bounds 校验。
**起点与终点都要过窗口与屏幕校验**——只校验起点时，一次「从窗口内拖到屏外空隙」的操作
会静默丢掉后半段轨迹，结果是元素被拖到半路就松开且不报错。

**起点固定为元素中心**：`drag` 只有终点可从 `value` 指定，起点取 `target.bounds.center`。
对 `e*` 语义元素来说这一步没法绕开——AX 边界由控件自己决定，文本区的边界是整个可滚动文档，
中心点落在窗口外会先被越界检查拦下。需要精确控制起点时，先用 `register_points` 把起点登记成
`v*`（`bounds` 只有你给的那一小块），再对 `v*` 发 `drag`。macOS 真机已验证这条路径：
登记 `(187, 173)` 后 `drag value="427,173"`，回读 `AXSelectedText` 得到
`"lpha beta gamma delta epsilon zeta"`（文本 `alpha beta gamma delta epsilon zeta`，
即从第 2 个字符起向右选中 29 字符），而同一元素直接用 `e1` 发 `drag` 时起点被投影到
`(438.5, 330.5)`——文本区下方空白处，拖完选区为空。

这组动作对 **AX 元素（`e*`）同样可用**，不必先登记成视觉点：拿到 `e12` 后直接
`act("e12", "click")` 会把它投影成坐标目标再注入。典型场景是某个控件 `AXPress` 无响应
（自绘控件 / 被遮挡），需要改用真实鼠标。反过来 `press` 不会退化成 `click`——前者是 IPC
（不需前台），后者是事件流（要前台），副作用不同。

> [!WARNING]
> 鼠标注入动作对 `e*` 可用，但仍受**安静模式**约束：目标窗口不在前台且需要系统事件流时
> 会报 `NOT_QUIET_CAPABLE`。想对后台窗口「静默点一下」在 macOS 上做不到，`quiet=false`
> 只是显式放弃这个限制。

> [!IMPORTANT]
> 修饰键必须**同时**设两处才可靠：`CGEventSetFlags`（Chromium/Electron 靠它分发快捷键）
> 与真实按下修饰键（WebKit 部分输入框看物理状态）。原实现只取了第一个修饰词+最后一个键，
> `cmd+shift+t` 会静默变成 `cmd+t`——已修复，且所有参数解析都前置到发事件之前，
> 避免解析失败后修饰键卡在按下状态导致整个系统键盘失灵。

> [!NOTE]
> 滚轮事件**不携带坐标**，作用对象是「指针下方的视图」，所以实现里先 `move(point)` 再滚。
> 另外，合成的孤立滚轮事件（无手势相位）会被 macOS 事件路由丢弃：真机实测首个事件 100% 丢失、
> 后续方向随机。因此现在整个滚动序列都包在 `Began → Changed → Ended` 相位里，并打上
> `IsContinuous`；符号按原生约定取反（原生负值 = 向下）。

## 不打扰用户：安静模式（`quiet`，默认开启）

agent 调用这套工具时，用户往往正在电脑上干别的。抢焦点、把窗口拉到最前都是产品缺陷，
所以 `act()` 的 **`quiet` 默认是 `true`**：不打扰优先，做不到就明确报错。

判据是「**这次动作会不会改变当前前台窗口**」，而不是「目标窗口是不是前台」——用户此刻正在
用那个窗口时，点它不打扰任何人，不该误伤。

不需要前台（永远放行）：

- AX 语义动作：`press` / `set_value` / `focus` / `increment` / `decrement`（走 IPC，不投事件）
- `activate`：AXRaise，只在本应用内提窗口，不切换前台应用
- CDP 的所有动作：在浏览器进程内跑 JS

需要前台（目标不是前台时抛 `NOT_QUIET_CAPABLE`）：

```
click / right_click / double_click / middle_click / triple_click / scroll / drag / type_text / key_press
```

这九个动作都靠 `CGEventPost` 往系统事件流里投事件，而**事件由当前前台应用接收**——窗口不在前台，
事件就落到别人身上了。

还有一条隐含前提容易被忽略：**一律不提供 `window_id` 时，这些动作同样一律拒绝**。
键盘类动作不挑坐标，下游「坐标注入必须指定 `window_id`」的拦截兑不住它——剪贴板内容会被粘贴进
用户此刻正在用的任意应用。「不知道目标是不是前台」必须按不安全处理，而不是按安全处理。

```python
act("e12", "press")                    # ✅ 静默执行，用户完全无感
act("v3", "click")                     # ❌ NOT_QUIET_CAPABLE（目标在后台）
act("v3", "click", quiet=False)        # ✅ 调用方显式授权后才允许，此时改由 NOT_FRONT_WINDOW 校验
```

拒绝时的错误消息会给出出路（改用 AX 语义动作 / CDP，或显式 `quiet=false`），并**不留下任何
注入痕迹**——闸门在 `coords.execute()` 之前运行。

> [!IMPORTANT]
> **降级链路也要过闸门。** AX 的 `press` 失败会退化成 `click`（而 `click` 要前台）。闸门在这里
> 必须在**换掉动作名之前**判定，错误消息也保留原动作名（`press`）：
> 「动作 press 的 AX 实现失败，其等价降级动作 click 需要 5264 成为前台窗口才能执行」——
> 否则调用方会以为自己误发了 `click`。
>
> 退化成 `focus → activate`（纯 IPC）时不拦，但结果 `detail` 会写明「AX focus 失败，已降级为 activate」。

## 等界面变完再读（`wait_change`）

固定 `sleep` 是错的做法：要么等太久、要么不等够。`wait_change` 用 AXObserver 订阅窗口级
通知，阻塞到真变化或超时才返回。

```python
act("e12", "press")                    # 点「搜索」
wait_change(window_id=360, timeout=2)  # 等结果刷出来
get_ui_tree(window_id=360)             # 重读，拿到新节点
```

默认订阅 `AXTitleChanged / AXWindowResized / AXWindowMoved / AXUIElementDestroyed /
AXLayoutChanged / AXFocusedUIElementChanged`，**刻意不含 `AXValueChanged`**——它在滚动、
动画、光标闪烁时会连续触发，会让「等第一次变化」立刻误判为已完成。

`timed_out=True` 是正常返回值，不代表出错：说明这段时间界面没动（操作可能没生效），
或该应用根本不发通知（Electron 类常见），此时直接重取树即可。

> [!WARNING]
> PyObjC 的 `AXObserverCreate` 对回调对象很挑：一个用 `objc.callbackFor` 包装过的函数
> **只能被传给 `AXObserverCreate` 一次**。复用同一个包装件、或先 `callbackPointer()`
> 转成整数地址再传，都会报 `Callable argument is not a PyObjC closure`。
> `observer.py` 因此每次构造都重新包装，并把包装件与 `pyobjc_closure` 都挂在实例上保活。

## 点击之后：界面到底变了没有（`verify=true`）

坐标注入是盲打。元素失效、窗口刚被挤动、按钮就在你点的像素旁边 3px——动作都会返回
`ok`，但什么都没发生。调用方拿不到任何负反馈，只会在后续步骤里持续失败且原因不明。

任何注入类动作都可以传 `verify=true`，动作前后各截一张窗口图、降采样成 48×48 后逐像素比对：

```python
act("v3", "click", verify=True)
# => {"ok": true, ..., "change": {"changed": true, "change_ratio": 0.0048, "sample": 48, "capture_ms": 379.5}}
act("e12", "press", verify=True)   # AX 语义动作同样生效
```

> [!NOTE]
> AX 语义动作（`press` / `set_value` / `focus` …）也会拍基准、也会回填 `change`。
> 早期版本在 AX 成功分支直接返回，`verify` 被静默丢弃（`change` 永远是 `None`），
> 调用方无法区分「校验通过」与「根本没校验」——现在两者不会再混。

三种结论必须分清，不能混为一谈：

| 字段 | 含义 | 调用方该做什么 |
|---|---|---|
| `changed: true` | 变化像素占比 > 0.2% | 正常 |
| `changed: false` + `suspect: "no_visible_change"` | 截图成功，但像素几乎没动 | **不要**盲目重试，先确认元素是否真的还在原位 |
| `unknown: true` | 截图本身失败 | 校验没做成，不代表没变化；别据此判定失败 |

阈值常数在 `vision/diff.py` 顶部：`DEFAULT_SAMPLE=48`、`PIXEL_DELTA=12`（单通道差）、
`DEFAULT_CHANGE_RATIO=0.002`。降采样本身就起到去噪作用，光标闪烁/抗锯齿抖动通常落在 ±6 以内。

> [!WARNING]
> **不要用「取文件尾部 N 字节」解析 TIFF。** 本机 `sips` 输出带 ICC profile，
> 文件末尾 3.3KB 是 ICC 数据、像素条在头部（`StripOffsets=38`）。按尾部偏移取数据会
> 完全落进 ICC：两份 ICC 一模一样，于是**任何两张图都被判为「没变化」**，
> 而且不报错。`diff.py` 现在解析 IFD 标签（`StripOffsets` / `StripByteCounts` / `SamplesPerPixel`），
> `tests/test_diff_tiff.py` 用带 ICC 尾部的真实 TIFF 字节流锁死这条回归。

### 校验粒度有上限

48×48 下，一行 13pt 文字只占不到一个像素。真机实测：在已经放大过的文本区里再粘一行字，
`ratio` 可能仍是 0（确实变了，但被降采样抹平）。能稳定测出变化的是**结构性变化**：
弹窗、菜单、页面跳转、缩放、翻页。需要逐行文本级校验时，用 AX 读 `value` 或 CDP 读 DOM，
别指望像素 diff。

## 危险动作清单：谁定义、怎么改

内置基线（`policy.DEFAULT_RULES`，43 个英文词 + 中文词 + 2 条正则）**不可关闭**，只可增量叠加：

```jsonc
// ~/.config/say-pilot/risky.json
{
  "words": ["退订", "注销账户"],      // 追加拦截词
  "allow": ["取消删除", "清空搜索框"] // 白名单，优先级最高
}
```

加载顺序：内置 → `~/.config/say-pilot/risky.json` → `$SAY_PILOT_RISKY_FILE` → 调用方显式传入。
文件不存在就跳过；**存在但 JSON 非法或正则非法必须报错**（静默失败是最危险的模式）。

- 英文词走**词边界**匹配，所以 `send` 不会误伤 `Sender address`；中文走子串匹配（中文没有词边界）
- 命中时错误信息里会带上命中的规则原文，方便判断是配置问题还是真危险
- 已知取舍：`取消删除` 需要显式写进 `allow`。白名单是精确字符串匹配，不做语义推理

## 多屏混合 DPI

macOS 有三套坐标系，混淆一次就是一个「点偏一格」的谜案：

| 坐标系 | 谁用 | 本机值 |
|---|---|---|
| 全局逻辑坐标 | `CGEvent` 注入、`CGWindowList` 窗口 bounds | 1680×1050 |
| 显示器逻辑 bounds | 枚举显示器；**副屏 origin 可以是负数** | 单屏从 (0,0) 开始 |
| 物理像素 | 截图输出 | 3360×2100（scale 2.0） |

`vision/capture.py` 的 scale 用「像素宽 ÷ 逻辑宽」反推，**刻意不用 `NSScreen.backingScaleFactor`**
——后者在多屏混用时按主屏取值，副屏会算错。

坐标注入前会检查目标点是否落在真实显示器上。副屏斜挂时屏幕之间有**空隙**，落进去的点
不报错但事件会被系统丢弃；`screens.display_at()` 会直接拒绝并附上完整布局。

## 已知限制

- `type_text` 走剪贴板粘贴（`pbcopy` + Cmd+V），会短暂占用剪贴板，结束后按快照原位还原（含图片/文件/富文本，按 UTI 逐项存取）；中文/emoji 只能走这条路。发完 `Cmd+V` 后要等 80ms 再还原，否则目标应用会读到旧剪贴板内容、表现为「返回成功但没写进去」
- Windows 上的 `type_text` 是 SendInput Unicode 事件流，落点是当前焦点控件。注入前会校验 UIA 焦点，
  不匹配就报 `RISKY_BLOCKED` / `ACTION_UNSUPPORTED` / `UNRESOLVABLE`（`quiet=false` 不放行这类拒绝）；
  焦点查不出来时只放行「窗口内唯一可编辑控件」，多个可编辑控件一律拒绝。macOS 侧暂未加这条校验
- 坐标注入强制要求目标窗口是**前台窗口**，否则拒绝执行。UIA 语义动作（含 `scroll`）不受这条约束——
  它们是进程内 IPC，不进系统事件流。只有语义滚动失败后落到滚轮注入才需要前台
- `scroll` 在 Windows 的 UIA 目标上走 `ScrollPattern`：不动前台、不抢焦点，滚到边界报 `AT_EDGE`
  （终态，不重试也不降级）。`quiet=true` 时语义滚动失败不会静默降级成滚轮注入；
  想让它降级得显式传 `quiet=false`。AX 侧没有滚屏语义等价物，macOS 的 `scroll` 仍走坐标注入
- `ScrollPattern` 只提供 Small / Large 两档，没有像素级增量；`|格数| >= 3` 走 Large
- 控件不报 `VerticalScrollPercent`（自绘列表常见）时，滚动的位移无法验证，结果标 `uncertain=true`。
  这既不是成功也不是失败——拿不到读数就不冒充读数
- `quiet` 默认 `true`：所有注入类动作在目标不在前台时直接拒绝（`NOT_QUIET_CAPABLE`），而不是帮你切台。
  若你的脚本确实需要点击后台窗口，显式传 `quiet=false`，并自行承担抢焦点的后果
- 没给 `window_id` 时，所有注入类动作**一律拒绝**（包括 `type_text` / `key_press`）：
  鼠标事件不挑坐标，键盘事件更不挑——不拦就会把剪贴板贴进用户当前在用的任意应用
- `quiet` 只保证**不切前台应用**，不保证**零影响**：AX 语义动作仍可能改变应用内的焦点元素，
  `activate` 仍会把窗口在本应用内提到最前
- 含危险语义（删除/提交/支付…）的元素走坐标路径时默认拒绝，需显式 `allow_risky=true`
- `e*` / `v*` / `c*` 三种 element_id 都是 30s TTL，过期返回 `STALE_ELEMENT`。
  `c*` 句柄重生后旧 ID 不会复用，拿过期 ID 只会报错，不会误点到别的元素
- CDP 的多标签页：`c*` 绑定采集时那个标签页，页面关闭报 `WINDOW_NOT_FOUND`；
  同端口有多个页面且无法确定归属时报 `UNRESOLVABLE`（**不猜**）
- 纯桌面环境下的访达（没有打开任何窗口）不算有窗口：只有桌面背景层，会被过滤掉
- 访达的采集耗时由内容决定（1609 节点 ≈ 31s 纯 IPC），不是噪声问题；增量更新要靠 `wait_change` + 重读，不是靠调参
- CDP 的 `bounds` 是页面 CSS 像素、原点在页面而不是屏幕，**不能**直接喂给坐标注入
- CDP 的 `type_text` 是设 value 后派发 `input`/`change` 事件，与真实键入有差异（不触发逐字符的 keydown）
- CDP 要求浏览器带 `--remote-debugging-port` 启动；默认不允许远程调试的实例不会被接管
- CDP 的 `right_click` / `double_click` / `scroll` 走页面内事件（`contextmenu` / 两次带 `detail` 的 `click` + `dblclick` / 找最近可滚祖先 + `scrollTo`），
  不产生系统级输入事件。真机验收（headless Chrome + 自带事件记录的页面）：右键得到 `[contextmenu, detail=0, button=2]` 且不混入普通 `click`；
  双击得到 `[click detail=1, click detail=2, dblclick detail=2]`；`scroll down:3` 使 `scrollY` 0→1932；
  容器内滚动落在 `overflow:auto` 祖先上（`pane.scrollTop` 0→192）而窗口不动
- CDP 滚动的「目标」可以是文本节点：无障碍树里文本节点的 `backendDOMNodeId` 指向 `#text`，
  对它调 `scrollIntoView` 会抛 `TypeError`，所以实现先回退到 `parentElement`
- CDP 滚动会回读滚动位置，没位移就报 `AT_EDGE`（终态）；只在目标确实看不见时才
  `scrollIntoView`，否则 `block:'start'` 会把容器拉回顶部，连续滚动永远到不了底
- 坐标通道支持 `click` / `right_click` / `double_click` / `triple_click` / `middle_click` / `scroll` / `type_text` / `key_press`，其余语义动作（`set_value`、`increment`、`decrement`）无等价物
- `verify` 只看**目标窗口**有没有变化，识别不了「变化发生在别处」（例如点偏后另一个窗口弹出了菜单）
- `verify` 的 48×48 粒度抓不住逐行文字级的小改动（见上文「校验粒度有上限」）
- `sips` 采样对受保护内容（视频/DRM）可能挂住，硬超时 8s，超时按 `unknown` 上报
- 多屏只在单屏真机上验证过；负 origin 与混合 scale 仅单测覆盖
- `screencapture -l` 在窗口刚被程序化改过尺寸、阴影状态还没重排完时会把窗口边缘一起拍进来（像素宽多出一截、高不变）。这会让 `scale` 算大、坐标系统性偏移。`verify_scale` 已补按像素的宽度判据拦住它（报 `OUT_OF_BOUNDS`，不返图），但**不会自动重试**——调用方重取一次窗口/等窗口重排完再截就能拿到干净的图
- 坐标通道的滚动只验证过浏览器长页面与原生可滚视图，未覆盖触控板式惯性动画会反向回弹的应用
- `drag` 的**起点固定为 `target.bounds.center`**，只有终点能从 `value` 指定。起点要精确控制就先 `register_points` 登记成 `v*`（`bounds` 由你给的那一小块决定）再对 `v*` 发 `drag`：macOS 真机已验证（登记 `(187,173)` 后 `drag value="427,173"`，回读 `AXSelectedText` 得 `"lpha beta gamma delta epsilon zeta"`），直接对文本区 `e*` 发 `drag` 则起点被投影到元素中心、落在文本下方空白、选区为空
- `drag` 已拿到 macOS 真机证据（文本编辑文本区内选区，回读 `AXSelectedText` 确认真实拖拽）；Windows 侧仍待真机验：本环境里 `SendInput` 被整体禁止（`MOVE`/`LEFTDOWN`/`LEFTUP` 全部返回 `0` + `ERROR_ACCESS_DENIED(5)`，而 `SetCursorPos` 正常，`BlockInput(FALSE)` 也返回 5 解不开）。**已排除「夹具建错桌面」这个原因**：用 `CreateProcessW` + `lpDesktop="winsta0\Default"` 可以把夹具直接放到交互桌面（`GetThreadDesktop` 反查为 `Default`），在该夹具上 `is_front_window=True`、`assert_typing_target` 放行、`focus_state` 报 `has_focus=True / in_window=True / is_edit=True`，但 `SendInput` 仍然 `0/20` + 错误 5、回读输入框没变。所以这是本机对合成输入的策略限制，不是跨桌面定位问题；换个允许 `SendInput` 的机器再验。走查中另发现并修掉了一个不依赖环境就能确认的缺陷：拖拽中间帧把像素值直接塞进 `MOUSEEVENTF_ABSOLUTE` 的 `dx`/`dy`，而该字段的空间是 0..65535，轨迹会整个塌到屏幕左上角（已改为 `_move_input()` 归一化，单测逐帧断言）
- UIA 每次动作都要重起一次 PowerShell 桥接进程（冷启动 200~400ms）：`AutomationElement` 是 COM 对象，无法跨进程持有，这不是可优化点
- 树采集预算只在**输出侧**生效：收紧 `max_nodes` / `max_depth` 不会减少 IPC 次数，省的是返回体积与上下文 token，不是采集时间（要省时间请用 `query` 或窄化 `window_id`）
- `text_limit` 默认不截断（AX 侧）；UIA 侧默认 1000 字符且有上限，两条通道的默认值不同是因为各自的历史行为不同，改了任何一个都会让老调用方的输出突变
- UIA 采集默认上限 4000 节点（`truncated=true` 并附 `truncated_reason`）；超大列表应先用 `set_value` 设过滤条件再取树，或显式传 `max_nodes`
- UIA 的 `press` 是进程序调用，与真实鼠标点击有差异：不移动光标、不产生 hover/focus 副作用，部分自定义控件只监听鼠标事件时会无视 `InvokePattern`
- 快命令只做整句匹配，不做长句里的局部动作识别；浏览器限定句式只在识别到浏览器进程时生效，复杂请求应交给模型或 `act`
- 语音链路已完成 macOS 真实麦克风回环、系统默认 TTS、TTS→STT 回环与悬浮窗开始 / 暂停验收；Windows 上的麦克风采集、`System.Speech` 和 Tk 悬浮窗目前只有自动化测试，仍需 Windows 真机验收
- 第三方模型与转写只验证了协议和本地 HTTP 环回，没有向任何真实第三方服务发过请求；不同模型对 `tools` / function calling 的支持程度仍需按服务商确认
- 没有统一硬件环境下的延迟基准，因此只能确认快命令减少了模型往返、批量动作减少了工具往返、提前转写减少了尾部等待，不能给出未经测量的加速百分比
- Claude Code 插件采用标准目录与清单布局，但本机没有 `claude` CLI，尚未运行官方插件校验或在客户端内做安装验收

## 刻意不做的取舍

对照 ocu（`iFurySt/open-computer-use`）时列出的能力差距里，有五项核对证据后判定为
**不该做**，不是漏做——列在这里是为了让下一个人知道这些是权衡结果，不要当缺陷去补。
完整理由见 [DESIGN.md §15](./DESIGN.md)。

| 项 | 不做的理由（一句） | 替代手段 |
|---|---|---|
| 采集侧定向查找 | 采集期剪枝会**静默漏掉**命中项：表格 Cell/Row 文本在子节点被折叠进父 label，剪枝层看不到这层关系 | 停爬「结论与子树无关」的角色（Chrome 4236ms → 94ms）；再窄化 `window_id` |
| `select_text` | 选区语义在 AX / UIA / CDP 三条通道各不相同，给不出一致契约 | `focus` + 读 `value` + 自己拼好 + `set_value`（带回读校验） |
| 应用启动 | 启动必然抢前台，与 `quiet` 默认开启相矛盾 | 只枚举**已运行**的应用/窗口；启动交给宿主 agent |
| 轮次结束协议 | `notifications/turn-ended` **不是 MCP 标准方法**，宿主永不发；`mcp 2.3.0` 的 `MCPServer` 也没有注册通知回调的入口 | 30s 句柄 TTL + `prune_shots` 已经够了 |
| 全行为统一配置文件 | 只提供插件级 `say-pilot.conf` 管理 STT/TTS；采集与安全常量仍是真机实测收敛出来的，过早全部配置化会抬高「点偏」的归因成本 | 语音设置走用户配置文件；危险词清单使用 `policy` 文件 |

上表的取舍都是证据核对后的结论。原先列在这里的第六项——UIA `ScrollPattern`——**已经补上了**：
当时不做是因为开发机没有 Windows 环境，写出来只能给单测。现在有 Windows + WPF 环境，
就按真机验证的标准实现了，细节见上文「Windows 语义通道」与 DESIGN.md §12。

## 致谢

快命令、提前转写与模型解耦的设计参考了 [freefall](https://github.com/walidboulanouar/freefall)；语音停顿策略、本地滚动续作与 whisper.cpp 端点参考了 [opensky](https://github.com/saadkamal/opensky)。两个项目均以 MIT 许可发布，本项目按其公开思路在 Python 架构中重新实现；具体借鉴点与未迁移范围见 [DESIGN.md §16.7](./DESIGN.md)。
