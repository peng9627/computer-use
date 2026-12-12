# Windows 待测清单

macOS 上跑不了 UIA，以下路径只能在 Windows 真机确认。每条都写了「怎么造出场景」「看什么信号」「失败的典型表现」，可以直接照着做。

自动部分先跑这个：

```powershell
python scripts\windows_uia_selftest.py
```

它会自己起一个记事本、跑取树 / `set_value` / `focus` + `type_text` / 拒绝路径，打印 PASS / FAIL。下面「需人工」的项目脚本不会替你做，因为造场景需要改系统状态。

## 一、脚本已覆盖

| 项 | 预期 | 失败时的典型表现 |
| --- | --- | --- |
| `snapshot` 返回非空 UIA 树 | 记事本至少有一个 `EDIT` | 树为空 → PowerShell 桥接挂了或窗口句柄错了 |
| `set_value` 走 `ValuePattern` | 写入后回读一致 | 回 `VALUE_NOT_APPLIED`：控件收下了调用但没动 |
| `focus` + `type_text` | 文本落地，读回含预期串 | `RISKY_BLOCKED`：焦点校验误判，或 `focus` 没真置焦 |
| `type_text` 对无法校验的落点拒绝 | 报错而不是盲打 | 静默返回 ok 但写入别处 |

## 二、需人工造场景

### 1. `increment` / `decrement` 的 `NaN` 防护

不支持微调的 `RangeValue` 控件会返回 `SmallChange = double.NaN`。PowerShell 里 `NaN -le 0` 是 `False`，旧写法会把 `NaN` 带进加法、`SetValue(NaN)`，却照样回 `ok=true`。已改成 `[double]::IsNaN($step) -or $step -le 0`，但只能在 Windows 上验。

造场景：打开「设置 → 系统 → 声音」，找到输出音量滑块（典型的 `RangeValue` 且 `SmallChange` 有效，用来验正常路径）；再找一个 `SmallChange` 无效的滑块——系统设置里大部分滑块 `SmallChange` 为 `NaN`，例如「显示 → 亮度」在某些驱动上如此。

看什么：`act(action='increment')` 返回值必须**不是** `NaN`，且控件数值真的变了（前后各读一次 `get_ui_tree` 的 `value` 或点击后目视）。回 `ok=true` 但值没动就是没修好。

### 2. 跨虚拟桌面 → `DESKTOP_UNAVAILABLE`

`uia/win.py` 第 110 行：`OpenDesktop` 拿到 `IntPtr.Zero` 时报 `DESKTOP_UNAVAILABLE`，拿到句柄但 `FromHandle` 失败时报 `WINDOW_NOT_FOUND`。两者混在一起会让排查方向全错，所以要确认能区分。

造场景：记事本开在一个窗口，`Win+Ctrl+→` 切到另一个虚拟桌面；从原桌面按 `window_id` 发一次 `get_ui_tree`。

看什么：必须是 `DESKTOP_UNAVAILABLE`（带 `desktop` 与 `code` 字段），**不是** `WINDOW_NOT_FOUND` 也不是「树为空」。

### 3. `press` 的三段回退

`press` 依次试 `InvokePattern` → `TogglePattern` → `SelectionItemPattern`。记事本的按钮只有 Invoke，验不到后两段。

造场景：用带复选框的对话框（`TogglePattern`，如「不再询问」勾选框）和列表项（`SelectionItemPattern`，如任务管理器进程列表的一行）。

看什么：`detail` 里报的 pattern 名与实际控件能力一致；对复选框 `press` 应真的切换勾选状态。

### 4. `ScrollPattern` 的 `UNVERIFIED` → uncertain

`uia/win.py` 第 485 行：控件报可滚但百分比读不出来时置 `UNVERIFIED`，上层放行成 `uncertain`（不重试、不降级）。

造场景：找自绘滚动容器（部分 Electron / Qt 应用），`VerticallyScrollable=true` 但 `VerticalScrollPercent = -1`。

看什么：返回 `uncertain=true` 而不是 `ok=false`；且**没有**静默降级成滚轮注入（前台窗口不应变化）。

### 5. `VALUE_NOT_APPLIED` 的读回比对

`set_value` 写完会回读精确比对。要确认这个分支真能触发。

造场景：对一个带输入掩码/格式化的控件（如日期选择器的文本部分）写一个不符合格式的值。

看什么：报 `VALUE_NOT_APPLIED`，且**只重读、不重写**（重写会造成第二次副作用）。

### 6. `drag` 的副屏与负 origin 坐标

`vision/coords.py` 的 `_move_input()` 已改为 `ABSOLUTE | VIRTUALDESK` 并按虚拟桌面换算，但只有单测覆盖负 origin。

造场景：副屏摆在主屏左侧（副屏 origin 为负），把窗口拖到副屏，`act(action='drag', value='<副屏内终点>')`。

看什么：拖拽轨迹落在副屏内，不塌到主屏左上角；中间帧可见（拖慢一点观察）。

### 7. `quiet=false` 的降级链

`quiet=true` 时 AX/UIA 语义动作失败**不会**降级成点击。要确认 `quiet=false` 才放开。

造场景：对自绘按钮（无 `InvokePattern`）发 `press`。

看什么：`quiet=true` → 明确失败；`quiet=false` → 降级为点击且 `degraded=true`。

## 三、已知未覆盖

- 混合 DPI 多屏（不同 scale）：`scale_check` 在单屏验证过，跨屏未验
- 高 DPI（150% / 200%）下的截图几何：`verify_scale` 的按像素判据依赖「位图宽 == `_window_rect` 宽」，两者在 Windows 上都出自 `DWMWA_EXTENDED_FRAME_BOUNDS`，单测已钉住同源，但真机未验。造场景：把系统缩放设成 150%，截记事本，看 `scale_check` 是否为 `ok=true` 且 note 为 `scale=1.500`；再点窗口左下角一个已知控件，确认落点不偏
- Windows 上的 `type_text` 放行分支真机未验（拒绝分支已在隔离桌面的 WPF 夹具上验过）
- `wait_change` 在 UIA 目标上的通知名：目前只有 AX 侧的实测记录
