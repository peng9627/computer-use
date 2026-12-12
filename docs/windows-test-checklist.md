# Windows 待测清单

macOS 上跑不了 UIA，以下路径只能在 Windows 真机确认。每条都写了「怎么造出场景」「看什么信号」「失败的典型表现」，可以直接照着做。

自动部分先跑这个：

```powershell
python scripts\windows_uia_selftest.py
python scripts\windows_uia_selftest.py --pid 12345       # 指定已开的记事本
python scripts\windows_uia_selftest.py --hwnd 0x1A2B3C   # 指定窗口句柄
python scripts\windows_uia_selftest.py --no-notepad      # 不自动起记事本
```

它会把取树 / `set_value` / `focus` + `type_text` / 拒绝路径 / 错误码可区分性串起来跑，打印 PASS / FAIL。

为什么需要 `--hwnd`：`list_windows` 优先枚举输入桌面、只回退到当前线程桌面、两者不合并，所以目标窗口恰好开在代理自己的隔离桌面上时，按 pid 一条都找不到。句柄模式不按 pid 定位，也不会去杀进程（那个窗口不归脚本管理）。

`tests/test_uia.py` 里还有一套 WPF 夹具真机用例（`pytest tests/test_uia.py`），覆盖滑块（`RangeValuePattern`）、复选框（`TogglePattern`）、列表项（`SelectionItemPattern`）、`ScrollPattern` 与桌面错误分支。以前挂在「需人工造场景」下的三条（`NaN` 防护、上界步进、跨桌面错误码）已经全部落到自动化用例里，不再需要手改系统状态。

## 一、脚本已覆盖

| 项 | 预期 | 失败时的典型表现 |
| --- | --- | --- |
| `snapshot` 返回非空 UIA 树 | 节点非空、每节点带 `control_type`；报了截断就必须带原因 | 树为空 → PowerShell 桥接挂了或窗口句柄错了；全无 `control_type` → 快照字段缺失 |
| `set_value` 走 `ValuePattern` | 写入后回读一致 | 回 `VALUE_NOT_APPLIED`：控件收下了调用但没动 |
| `focus` + `type_text` | 有前台 → 文本落地、读回含预期串；无前台 → 明确拒绝（`NOT_FRONT_WINDOW` / `NOT_QUIET_CAPABLE`） | `RISKY_BLOCKED`：焦点校验误判，或 `focus` 没真置焦；报成 `INTERNAL`：把环境限制误报成缺陷 |
| `type_text` 对无法校验的落点拒绝 | 报错而不是盲打 | 静默返回 ok 但写入别处 |
| 无效句柄 | `WINDOW_NOT_FOUND` | 报成 `INTERNAL`：桥接脚本自身抛异常了 |
| 桌面名写错 | `PLATFORM_UNSUPPORTED` 且消息点名那个桌面 | 静默成功：`FromHandle` 在当前桌面上照常拿到树 |

## 二、需人工造场景

### 1. `increment` / `decrement` 的 `NaN` 防护

不支持微调的 `RangeValue` 控件会返回 `SmallChange = double.NaN`。PowerShell 里 `NaN -le 0` 是 `False`，旧写法会把 `NaN` 带进加法、`SetValue(NaN)`，却照样回 `ok=true`。已改成 `[double]::IsNaN($step) -or $step -le 0`。

**这条已有真机覆盖，不需要人工造场景**：`tests/test_uia.py` 的 WPF 夹具里有 `sldNaN`（`SmallChange=0`）与 `sldMax`（已在最大值），`test_range_value_step_guards_nan` / `test_increment_at_max_is_at_edge` 会跑出真实行为。WPF `Slider` 的默认 `SmallChange` 是 `0.1` 而不是 `1`，断言写「朝正确方向变了且回读一致」，写死步长 `1` 会把正确实现判成失败。

还有一条容易漏：值已经到上下界时 `SetValue` **既不抛异常也不改值**。不单独回判就会把「一动不动」报成步进成功，调用方据此以为值变了。现在报 `AT_EDGE`（带 `edge` / `value` / `step` / 上下界），它是终态结论：不重试、不降级成按键。

### 2. 跨桌面：三种失败必须分得开

`uia/win.py` 的 `$null -eq $root` 分支把三种情况拆开报：

| 错误码 | 含义 | 该改什么 |
| --- | --- | --- |
| `DESKTOP_UNAVAILABLE` | 指定的桌面根本打不开（带 `desktop` 与 Win32 `code`） | 会话/权限问题，或把 `CU_UIA_DESKTOP` 改成真实存在的桌面 |
| `DESKTOP_MISMATCH` | 桌面打得开、窗口也存在，但不在那张桌面上（带 `actual_desktop` / `thread_desktop`） | 把 `CU_UIA_DESKTOP` 改成窗口真正所在的桌面 |
| `WINDOW_NOT_FOUND` | 反查全部桌面都找不到这个窗口 | 窗口真的没了，重新 `list_windows` |

反查机制：`OpenWindowStation("WinSta0")` → `EnumDesktops` 逐个 `OpenDesktop` → `EnumDesktopWindows`，找到句柄就说明它在哪张桌面。这是唯一能把「桌面选错」与「窗口没了」分开的证据——`FromHandle` 在别的桌面上只会抛 `Unrecognized error`，与「窗口已关闭」表现完全一致。

还有一个更阴的失效：`SetThreadDesktop` 在已有窗口或钩子的进程里返回 `ERROR_BUSY (170)`，线程留在原桌面，而 `FromHandle` 只要求窗口对当前线程可见。所以窗口恰好也在原桌面时，`FromHandle` 照样成功——「`CU_UIA_DESKTOP` 写了个拿不到的桌面」被静默变成「在当前桌面正常干活」。现在「显式指定 + 切不过去 + 指定的不是本线程桌面」时会额外反查一次，不一致就报 `DESKTOP_MISMATCH`。

不需要人工切虚拟桌面也能验：`scripts/windows_uia_selftest.py` 直接把 `CU_UIA_DESKTOP` 设成不存在的名字，断言报 `PLATFORM_UNSUPPORTED` 且消息点名那个桌面；再对 `0x0FFFFFFF` 发一次 `snapshot`，断言报 `WINDOW_NOT_FOUND` 而不是 `INTERNAL`。

注意 `$HOME` 是 PowerShell 的只读自动变量（大小写不敏感），反查结果不能存进 `$home`：赋值会抛 `VariableNotWritable`，配合 `$ErrorActionPreference='Stop'` 直接把脚本打断，stdout 空掉、退出码 `1`，上层只能报成 `INTERNAL`——本来要修的静默误报，换个名字就变成了另一种误报。`test_bridge_never_assigns_readonly_home_variable` 把这条钉住了。


### 3. `press` 的三段回退

`press` 依次试 `InvokePattern` → `TogglePattern` → `SelectionItemPattern`。

**这条已有真机覆盖**：WPF 夹具里 `btnPress`（Invoke）、`chkToggle`（Toggle）、`itemB`（SelectionItem），`test_press_button_changes_state_via_invoke_pattern` / `test_press_checkbox_uses_toggle_pattern` 会跑出真实 pattern 名。

有一个坑得记住：`TogglePattern.Toggle()` 在 WPF 上只 raise `Checked` / `Unchecked`，**不 raise `Click`**。用 Click 处理器做断言会把正确行为判成失败（曾经踩过）。

### 4. `ScrollPattern` 的 `UNVERIFIED` → uncertain

`uia/win.py` 的 `scroll` 分支（`if (-not $known) { $err = 'UNVERIFIED' }`）：控件报可滚但百分比读不出来时置 `UNVERIFIED`，上层放行成 `uncertain`（不重试、不降级）。

**行为契约已有单测锁定，真机场景未验**：`test_scroll_without_percent_is_uncertain_not_success` 构造 `percent_known=false` + `before_v / after_v = -1` 的桥接回包，断言 `ok=true` + `uncertain=true` 且 detail 含「无法回读验证」；`test_scroll_at_edge_is_a_terminal_conclusion` 钉住 `AT_EDGE` 不被当成 `ACTION_UNSUPPORTED`。

未验的部分是「真实自绘容器」（部分 Electron / Qt 应用）确实会返回 `VerticallyScrollable=true` 而 `VerticalScrollPercent=-1`。WPF 的 `ScrollViewer` 一律能报百分比（沙箱清单实测 `0 → 1.42%`），所以这条必须在那些应用上手验。

看什么：返回 `uncertain=true` 而不是 `ok=false`；且**没有**静默降级成滚轮注入（前台窗口不应变化）。

### 5. `VALUE_NOT_APPLIED` 的读回比对

`set_value` 写完会回读精确比对。

只读控件单独分叉：`ValuePattern.SetValue` 对只读控件抛 `InvalidOperationException("Value is read-only.")`，而 PowerShell 会把它包成 `MethodInvocationException`——只看顶层类型的 `catch` 会归成 `EXCEPTION`，上层再报 `INTERNAL`。真机上就是这么发生的（清单第 6 条一度报 `INTERNAL: UIA set_value 失败：EXCEPTION`，而清单断言带 `or e.code is INTERNAL` 兜底，把它放过了）。现在三处都改了：`set_value` / `increment` / `decrement` 前置判 `IsReadOnly` 并回 `reason='read_only'`，上层翻成 `RISKY_BLOCKED`（提示指向 `type_text` 或换控件）；`catch` 递归解包 `MethodInvocationException` 再分类。真机实测：`txtReadOnly`（`IsReadOnly=True`）报 `RISKY_BLOCKED: 元素 'txtReadOnly' 是只读的，拒绝写入（当前值 'locked'）`。

**行为契约已有单测锁定，真机场景未验**：`test_value_not_applied_is_not_reported_as_success` 构造 `{"ok": false, "error": "VALUE_NOT_APPLIED", "applied": false}`，断言报 `INTERNAL`（不是成功）、消息带上期望值、hint 含「不要直接重试」——最后一点是关键：重写会造成第二次副作用。`test_read_only_value_write_is_risky_blocked_not_internal` / `test_read_only_range_step_is_risky_blocked_not_internal` 钉住只读两条。

未验的是「让真实控件忽略一次**合法**写入」，这需要一个输入掩码/格式化控件：给日期选择器的文本部分写不符合格式的值。沙箱里的 WPF 夹具没有这类控件，加一个又只能证明「我加的那个控件会拒」。

### 6. `drag` 的副屏与负 origin 坐标

`vision/coords.py` 的 `_move_input()` 已改为 `ABSOLUTE | VIRTUALDESK` 并按虚拟桌面换算，但只有单测覆盖负 origin。

造场景：副屏摆在主屏左侧（副屏 origin 为负），把窗口拖到副屏，`act(action='drag', value='<副屏内终点>')`。

看什么：拖拽轨迹落在副屏内，不塌到主屏左上角；中间帧可见（拖慢一点观察）。沙箱里 `SendInput` 被整体拒绝，这条只能换机器验（详见 `README.md` 的「已知限制」）。

### 7. `quiet=false` 的降级链

`quiet=true` 时 AX/UIA 语义动作失败**不会**降级成点击。要确认 `quiet=false` 才放开。

**行为契约已有单测锁定**：`test_quiet.py` 的 `test_ax_failure_does_not_silently_degrade_to_foreground_action` 断言 `press` 的 AX 失败后降级成 `click`（要前台）时被拦在降级处、报 `NOT_QUIET_CAPABLE` 且不留注入痕迹；成对的是 `test_ax_failure_degrades_normally_when_quiet_false`，断言 `quiet=false` 时同样失败会正常降级。另 `test_ax_uncertain.py` 的 `test_dispatcher_does_not_degrade_on_uncertain` 钉住「结果不确定绝不补一次点击」（与 quiet 取值无关）。

未验的是真机上的自绘按钮（无 `InvokePattern`）：沙箱里切不了前台，`quiet=false` 的点击降级路径会先被前台闸门拦下。

造场景：对自绘按钮（无 `InvokePattern`）发 `press`。

看什么：`quiet=true` → 明确失败；`quiet=false` → 降级为点击且 `degraded=true`。

## 三、已知未覆盖

- 混合 DPI 多屏（不同 scale）：`scale_check` 在单屏验证过，跨屏未验
- 高 DPI（150% / 200%）下的截图几何：`verify_scale` 的按像素判据依赖「位图宽 == `_window_rect` 宽」，两者在 Windows 上都出自 `DWMWA_EXTENDED_FRAME_BOUNDS`，单测已钉住同源，但真机未验。造场景：把系统缩放设成 150%，截记事本，看 `scale_check` 是否为 `ok=true` 且 note 为 `scale=1.500`；再点窗口左下角一个已知控件，确认落点不偏
- 跨桌面的**读取与语义动作**已在本机实测（隔离桌面 `exebox-*` 上跑代理，目标在 `Default`）：把 WPF 夹具用 `CreateProcessW` + `lpDesktop="winsta0\\Default"` 放到交互桌面后，`snapshot` / `press` / `set_value` / `increment` / `scroll` / `focus_state` **6/6 通过**（`snapshot` 99 节点、`press` 命中 `InvokePattern` 且状态 `IDLE → INVOKED`、`set_value` 回读 `cross-desktop`、`increment` 50 → 50.1、`scroll` 0 → 1.42%、`focus_state` 报 `aid=txtInput has_focus=True`）。零配置直接 `snapshot` 枚举 `Default` 上 Chrome / ChatGPT 等 8 个真实窗口也是 8/8 成功。
- 真正跨不过去的是**注入类动作**：同样跨桌面调 `type_text`，前置闸门全放行（`is_front_window=True`、`assert_typing_target` 报「焦点在输入控件 txtInput」），但 `SendInput` 只注入 `0/20` 个事件、`GetLastError=5 (ERROR_ACCESS_DENIED)`，回读 `txtInput` 仍是 `seed`。所以「`type_text` 真把字打进去」只能在交互桌面上手验
- `wait_change` 在 UIA 目标上的通知名：目前只有 AX 侧的实测记录
