# computer-use

macOS 桌面自动化的 MCP Server。以 **Accessibility 树为主路径**，视觉截图 + 坐标注入为兜底，两条通道共用同一套 `element_id → action` 抽象。

设计文档见 [DESIGN.md](./DESIGN.md)。

## 当前状态

**骨架可运行，AX 主路径已在真机上跑通并修掉一批采集/降级缺陷**。

| 模块 | 状态 |
|---|---|
| 类型 / 权限探测 / 窗口枚举 | ✅ 真机验证；按 pid 定位窗口（桌面背景层与 1px 代理窗口已排除） |
| 视觉截图 + 坐标换算 | ✅ 真机验证（3360×2050 像素 → scale 2.0，宽高一致） |
| AX 树采集与裁剪 | ✅ **真机验证**：文本编辑 5 节点 / 备忘录 100 / 访达按窗口 544（噪音已剔除） |
| AX 语义动作 | ✅ **真机验证**：press（访达返回 6.5ms）、set_value（备忘录搜索框，读回一致）、focus（文本区 3.1ms） |
| Resolver / Dispatcher / 三道安全检查 | ✅ 52 项单测通过（含降级与焦点等价路径） |
| MCP 工具面 | ✅ 5 个工具注册成功，工具层端到端验证通过 |
| 按窗口 / 按 pid 精准采集 | ✅ 真实数据验证（访达全量 11s → 按窗口收敛；pid 自动收敛到最靠前窗口） |
| 视觉节点化（OCR） | ❌ 占位 |
| CDP 浏览器通道 / AXObserver | ❌ 未开始 |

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
cd /Users/yi/IdeaProjects/computer-use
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
.venv/bin/python -m computer_use.mcp_server
```

## 需要的系统授权

> [!IMPORTANT]
> TCC 授权绑定**二进制路径**。更换 Python 解释器、重建 venv、升级依赖都可能重置授权。

1. **辅助功能**（AX 树读写、事件注入）— 当前状态：**已授予**（2026-12-11 验证通过）
   - 系统设置 → 隐私与安全性 → 辅助功能 → 添加 `.venv/bin/python`
2. **屏幕录制**（窗口截图）— 当前状态：**已授予**

未授予辅助功能时：`AXIsProcessTrusted()` 返回 false，AX 树为空。此时只有视觉通道可用。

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
AX 采集（2026-12-11，按窗口，已做噪声裁剪）
文本编辑 / config.toml   5 节点    ~130ms   （滚动条+标题栏幽灵按钮已剔除）
备忘录   / 备忘录        100 节点  ~215ms
访达     / 两个窗口      544 节点  ~6.8s    ← 纯 IPC 时间，内容本身收敛，非噪声
活动监视器 / 全量        3000 节点 48s      ← MAX_NODES 截断，按窗口采集后不再触发

AX 语义动作
访达「返回」按钮 → AXPress    → ok, channel=ax, 6.5ms, 窗口标题随之变化
备忘录搜索框     → set_value → ok, channel=ax, 7.2ms, 读回 value 一致
文本编辑 TextArea → set_value → ok, channel=ax, 4.9ms（整篇文档被替换，注意破坏性）
文本编辑 TextArea → press(不可用) → 降级 click → OUT_OF_BOUNDS + 正确 hint
```

> [!WARNING]
> `set_value` 对文本编辑类元素是**整体替换**（AXValue 赋值），不是在光标处插入。
> 只想插入文本请用 `type_text`（剪贴板粘贴）；只想聚焦请用 `focus`。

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

## 已知限制

- `type_text` 走剪贴板粘贴（`pbcopy` + Cmd+V），会短暂占用剪贴板，结束后恢复；中文/emoji 只能走这条路
- 坐标注入强制要求目标窗口是**前台窗口**，否则拒绝执行
- 含危险语义（删除/提交/支付…）的元素走坐标路径时默认拒绝，需显式 `allow_risky=true`
- element_id 有 30s TTL，过期返回 `STALE_ELEMENT`
- 纯桌面环境下的访达（没有打开任何窗口）不算有窗口：只有桌面背景层，会被过滤掉
- 访达的采集耗时由内容决定（544 节点 ≈ 6.8s 纯 IPC），不是噪声问题；要更快需上 AXObserver 增量订阅
- 坐标通道只支持 `click` / `activate` / `type_text` / `key_press`，其余语义动作（`set_value`、`increment`、`decrement`）无等价物