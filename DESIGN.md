# computer-use 设计文档

macOS 桌面自动化 MCP Server。核心思路：**以 Accessibility 树为主路径，视觉截图 + 坐标注入为兜底路径，两者共用同一套 `element_id → action` 抽象。**

## 1. 设计目标

| 目标 | 说明 |
|---|---|
| 语义优先 | 优先按元素（角色/标题/标识）操作，而非像素坐标 |
| 能力降级 | 主路径不可用时自动退到视觉路径，调用方无感 |
| 安全收敛 | 坐标注入属于高风险动作，默认受更严格约束 |
| 可观测 | 每次操作返回"用了哪条路径、命中了哪个节点、耗时多少" |

非目标：通用 GUI 万能代理、跨平台（Windows/Linux）、游戏反检测对抗。

## 2. 分层架构

```mermaid
flowchart TD
    subgraph 调用层
        M["MCP 工具<br/>list_windows / get_ui_tree / act / screenshot"]
    end
    subgraph 解析层
        D["TargetResolver<br/>element_id → Target"]
        C["TreeCache<br/>AX 树 + 视觉节点缓存"]
    end
    subgraph 执行层
        A["AxTarget<br/>AXUIElementPerformAction"]
        V["CoordTarget<br/>CGEventPost"]
    end
    subgraph 采集层
        AX["AXProvider<br/>AXUIElement 递归"]
        SS["VisionProvider<br/>screencapture + 分割"]
        CDP["CdpProvider<br/>浏览器页面(可选)"]
    end

    M --> D --> C
    D --> A
    D --> V
    C --> AX
    C --> SS
    C --> CDP
```

关键约束：**解析层不关心 target 从哪来**，执行层只对 Target 接口编程。新增采集通道不影响上层。

## 3. Target 抽象

```python
class Target(Protocol):
    kind: Literal["ax", "coord"]
    element_id: str
    label: str            # 人类可读描述，便于日志与审计
    bounds: Rect          # 逻辑坐标，永远非负宽度
    stale: bool           # 采集后被判定失效
```

- `AxTarget` 额外持有 `AXUIElement` 引用与可用动作列表
- `CoordTarget` 额外持有估算置信度与来源（OCR / 视觉分割 / AX 边界投影）

两者可相互转换：`AxTarget` 可在执行失败时投影出 `CoordTarget`（取 bounds 中心）走降级。

## 4. 元素 ID 分配

ID 格式：`e<递增序号>`，会话内唯一且稳定，**跨刷新不保证稳定**（元素消失则其 ID 作废）。

- 解析层维护 `element_id → Target` 映射，按 `(pid, window_id)` 隔离命名空间
- 多窗口同应用必须隔离，否则 `e3` 指哪个窗口的按钮无法确定
- 调用方持有过期 ID 时返回 `STALE_ELEMENT` 并附建议（重新取树）
- 默认 TTL 30 秒

## 5. 主路径：AX 树

### 5.1 采集

从 `AXUIElementCreateApplication(pid)` 递归，采集属性：

`AXRole / AXSubrole / AXTitle / AXDescription / AXIdentifier / AXValue / AXEnabled / AXFocused / AXPosition / AXSize / AXActions`

注意：`AXPosition`、`AXSize` 返回 `AXValue` 包装，须用 `AXValueGetValue` 解包成 `CGPoint` / `CGSize`。

### 5.2 裁剪（树太胖必须压缩）

1. 深度上限 40，节点上限 3000（超出置 `truncated=true`）
2. 白名单角色才输出，见 `ROLE_MAP`
3. 透明容器（`AXGroup`、`AXLayoutArea`、`AXScrollArea`、`AXSplitGroup` 等）不输出自身，子节点提升到父级
4. 无 `title/description/value` 的叶子节点丢弃；但 `AXCell`/`AXRow` 例外——它们没有自身文本，需把子节点文本折叠成 label
5. `AXWebArea` 内部不展开（交由 CDP 通道），只保留占位节点
6. 应用根节点上的 `AXMenuBar` 整棵跳过（实测占 224/239 节点）；按 `AXMenuBar` 属性比对身份，不要按角色
7. **按 `window_id` 采集**：从 `AXWindows` 里用 `AXPosition/AXSize` 与 `CGWindowBounds` 精确匹配目标窗口，
   只遍历该窗口子树。访达全量 1544 节点 / 11.4s，按窗口降到 308 节点 / 0.6s

### 5.2.1 采集实现要点

- 单次 AX 属性读取是跨进程 IPC，实测 0.1~8ms 不等，必须**每个元素每个属性只读一次**（`_Builder._a` 缓存）
- 采集分两段：`build_full` 一次性拉取完整树（含 bounds/enabled/focused），`select` 纯内存做白名单裁剪。
  不要"边遍历边裁剪"——被裁掉的祖先仍在遍历路径上，IPC 一分省不掉
- 表格会跨行复用同一个 `AXUIElement`（图标、手柄），同一元素最多展开一次，否则指数级重复
- 常量比较统一归一：`int(AXError) == 0`，不要直接和 pyobjc 的 NSObject 包装比较

### 5.3 定位优先级

`AXIdentifier` 精确 > `AXTitle` 精确 > `role + title` > `role + 序号`。

`identifier` 是开发者显式设置的稳定锚点，应优先采用。

### 5.4 语义动作

| 动作 | 实现 |
|---|---|
| `press` | `AXUIElementPerformAction(el, kAXPressAction)`，失败回退 `AXConfirm` |
| `set_value` | `AXUIElementSetAttributeValue(el, AXValue, v)`，先查可写性 |
| `focus` | `AXUIElementSetAttributeValue(el, AXFocused, True)` |
| `increment` / `decrement` | 对应 AX action |

语义动作不产生系统级输入事件，不存在误触其他窗口的风险，是主路径最安全的形式。

### 5.5 变更等待（规划中）

不使用固定 sleep。用 `AXObserver` 订阅 `AXValueChanged`、`AXTitleChanged`、`AXUIElementDestroyed`、`AXFocusedUIElementChanged`，配合超时兜底。

## 6. 兜底路径：视觉

### 6.1 触发条件

| 条件 | 判定 |
|---|---|
| 权限缺失 | AX 根节点无子节点（`is_empty_tree`） |
| 树过瘦 | 节点数 < 5（`is_too_sparse`） |
| 目标区域无命名节点 | 父容器子节点全是无 title 的 Group |
| 连续失败 | 同一 ID 操作失败 ≥ 2 次 |
| 明确声明 | 调用方传 `force_vision=true` |

### 6.2 坐标闭环（关键）

```mermaid
flowchart LR
    A["目标窗口 windowID"] --> B["CGWindowListCopyWindowInfo<br/>取 kCGWindowBounds (逻辑坐标)"]
    B --> C["screencapture -l windowID -x<br/>输出 PNG"]
    C --> D["scale = pixel_width / bounds.width"]
    D --> E["视觉模型 / OCR 给出窗口内像素坐标"]
    E --> F["逻辑坐标<br/>x = bounds.x + px / scale"]
    F --> G["注入前校验点落在 bounds 内"]
    G --> H["校验目标窗口为前台"]
    H --> I["CGEventPost 点击"]
```

必须处理的两个偏差源：

1. **Retina 缩放**：截图是物理像素，事件是逻辑坐标。scale 由截图实际宽度反推，**不得假设固定 2.0**（外接屏缩放档位会产生 1.5 等非整数倍率）
2. **多屏与负坐标**：副屏原点可能为负，窗口 bounds 必须实时取自 `CGWindowListCopyWindowInfo`

实现中 `Capture.pixel_to_logical()` 封装换算，`verify_scale()` 校验宽向与高向 scale 是否一致（不一致说明截图期间窗口尺寸变了）。

### 6.3 视觉节点化

为了让上层无感，视觉结果也被包装成 `Target(kind="coord", channel="vision")` 并分配 ID：

- OCR 文本框 + bounding box → `role=Text`，`label` 为文本内容
- 图标按分割结果给 `role=Icon`，`label` 为模型描述
- 与 AX 通道共用 ID 空间与树输出格式

这样 `act(element_id)` 无需知道目标是 AX 还是坐标。

### 6.4 安全检查（三道）

坐标注入是系统级输入，必须比主路径更保守：

1. **危险语义拦截**：label 命中 `RISKY_KEYWORDS`（delete/submit/pay/删除/提交/支付…）时默认抛 `RISKY_BLOCKED`，需 `allow_risky=true`
2. **边界校验**：注入前**重新读取**窗口 bounds（不信任截图时的缓存），点必须落在窗口矩形内（含 2pt 内缩）
3. **前台校验**：目标窗口必须是前台窗口，否则事件会落到其他应用

另外：`CGEventPost` 只发送一对 down/up，中间不插入其他事件；完整记录注入点用于审计。

## 7. 浏览器页面通道（可选，规划中）

Chrome/Safari 的网页内容在 AX 树里表现为单个 `AXWebArea`，内部节点不可靠。此时应走 CDP：

| 通道 | 能力 |
|---|---|
| `DOM.getDocument` | 真实 DOM 结构 |
| `Accessibility.getFullAXTree` | 与 AX 同构语义树 |
| `Runtime.evaluate` | 提取自定义属性 |

要求浏览器以 `--remote-debugging-port` 启动，或通过端口探测发现。优先级高于视觉兜底。

## 8. 通道选择决策

```mermaid
flowchart TD
    A["解析 element_id"] --> B{"Target.kind"}
    B -->|ax| C{"动作属于语义集?"}
    C -->|是| D["AX 语义动作"]
    C -->|否| E["投影为 coord 降级"]
    D -.执行失败.-> E
    B -->|coord| F["三道安全检查"]
    E --> F
    F --> G["CGEventPost"]
```

> [!IMPORTANT]
> 语义动作降级到坐标层必须**显式映射成坐标原语**（`COORD_FALLBACK`：press/focus/set_value → click），
> 否则坐标层会收到一个它不认识的 `press` 而抛"不支持该动作"。
> 降级标记要打在**最终返回的 ActionResult** 上——坐标层返回的是新对象，中间结果上的标记会丢失。

## 9. MCP 工具面

| 工具 | 参数 | 返回 |
|---|---|---|
| `permissions` | 无 | 辅助功能 / 屏幕录制授权状态 |
| `list_windows` | `include_offscreen?` | `window_id / pid / app / title / bounds` |
| `get_ui_tree` | `pid?`、`window_id?`、`force_vision?` | 压缩树 + `truncated` + `guidance` |
| `act` | `element_id`、`action`、`value?`、`allow_risky?` | 结果 + 通道 + `degraded` + `injected_point` |
| `screenshot` | `window_id`、`fmt?` | 路径 + 逻辑 bounds + `scale_check` |

`act` 的 `action`：`press / set_value / focus / increment / decrement`（语义）与 `click / type_text / key_press`（注入）。

### 文本输入的特例

`type_text` 无法用键盘事件模拟（中文、emoji、复杂输入法均失效），实现走**剪贴板粘贴**（`pbcopy` → Cmd+V），并在 `finally` 中恢复原剪贴板。

## 10. 权限与运行时

macOS 14 需要两项 TCC 授权：

| 权限 | 用途 | 缺失表现 |
|---|---|---|
| 辅助功能 | AX 读写、事件注入 | `AXIsProcessTrusted()` 为 false，AX 树为空 |
| 屏幕录制 | `screencapture` | 截图全黑/输出为空 |

启动时主动探测（`permissions.inspect()`）并明确报错，不静默降级。

> [!IMPORTANT]
> TCC 授权绑定二进制路径。更换 Python 解释器、重建 venv、或升级依赖导致解释器路径变化，都会**重置授权**，需重新在系统设置中勾选。系统自带 `/usr/bin/python3` 已内置 pyobjc，调试阶段直接用它可避开这个问题。

## 11. 模块划分

```
computer-use/
├── DESIGN.md
├── README.md
├── pyproject.toml
├── scripts/probe_ax.py        # 独立探测脚本，无第三方依赖
├── src/computer_use/
│   ├── types.py               # Rect / Target / TreeNode / 错误码 / 执行器协议
│   ├── permissions.py         # TCC 探测
│   ├── windows.py             # 窗口枚举、前台判定、边界校验
│   ├── ax/
│   │   ├── provider.py        # AX 树采集与裁剪
│   │   └── actions.py         # 语义动作
│   ├── vision/
│   │   ├── capture.py         # 截图与坐标换算
│   │   └── coords.py          # CGEventPost 注入
│   ├── resolver.py            # element_id → Target + 缓存
│   ├── dispatcher.py          # 通道选择、三道安全校验、降级
│   └── mcp_server.py          # MCP 工具面
└── tests/test_core.py         # 纯逻辑测试，不依赖 pyobjc
```

## 12. 实施状态

| 模块 | 状态 |
|---|---|
| types / permissions / windows | 已实现，真机验证 |
| ax.provider / ax.actions | 已实现，真机验证（press / set_value / focus 均生效；采集 5~544 节点，噪声已裁剪） |
| vision.capture / coords | 已实现，真机验证 |
| resolver / dispatcher | 已实现，52 项单测（含降级、焦点等价、幽灵窗口） |
| mcp_server | 已实现，工具层端到端验证 |
| 视觉节点化（OCR/分割） | 占位，未实现 |
| CDP 通道 | 未开始 |
| AXObserver 变更等待 | 未开始 |

## 13. 迭代顺序

1. ~~`scripts/probe_ax.py` 验证 AX 树读取与裁剪（单应用跑通）~~ ✅
2. ~~`resolver` + `ax.actions`：按 ID 完成 `press` / `set_value`~~ ✅（`focus` 同样验证）
3. ~~`vision.capture` + `coords`：准确截图并用固定坐标点验证换算~~ ✅
4. ~~`dispatcher`：验证三道安全校验与降级路径~~ ✅
5. ~~`mcp_server`：接入 agent~~ ✅
6. 视觉节点化：`VNRecognizeTextRequest` OCR → `Capture.project_bounds()` → `register_coord`
7. CDP 浏览器通道（`AXWebArea` 内部内容必须走 CDP）
8. AXObserver 增量订阅（访达 544 节点 6.8s 属于 IPC 固有成本，只能靠增量解决）

## 14. 未决问题

- 视觉节点化选型：优先 Vision framework `VNRecognizeTextRequest`（系统自带，无外部依赖）
- 树缓存失效策略：按窗口订阅 AXObserver，还是按次拉取全量
- 是否需要对"点击后界面变化"做一致性校验（操作前后截图 diff），防止无声点偏
- 危险动作清单由谁定义：静态语义表，还是首次运行学习
- 多屏混合 DPI（Retina + 普通屏）下的跨窗口操作如何统一坐标