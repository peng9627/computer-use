# say-pilot 设计文档

macOS 与 Windows 桌面自动化 MCP Server。核心思路：**以语义树为主路径（macOS 走 Accessibility，Windows 走 UI Automation），视觉截图 + 坐标注入为兜底路径，两者共用同一套 `element_id → action` 抽象。**

## 1. 设计目标

| 目标 | 说明 |
|---|---|
| 语义优先 | 优先按元素（角色/标题/标识）操作，而非像素坐标 |
| 能力降级 | 主路径不可用时自动退到视觉路径，调用方无感 |
| 安全收敛 | 坐标注入属于高风险动作，默认受更严格约束 |
| 可观测 | 每次操作返回"用了哪条路径、命中了哪个节点、耗时多少" |

非目标：通用 GUI 万能代理、Linux 桌面（没有 AX 也没有 UIA，只有视觉通道）、游戏反检测对抗。

> [!NOTE]
> Windows 不是非目标：它的语义通道由 `uia/` 提供，与 `ax/` 并列。两者共用
> `TreeSnapshot` 与 `element_id → action` 抽象，但采集方式完全不同（AX 是逐属性
> IPC 递归，UIA 是一次性取子树再内存重整），所以裁剪策略不能互相复用。

## 2. 分层架构

```mermaid
flowchart TD
    subgraph 调用层
        M["MCP 工具<br/>list_windows / get_ui_tree / act<br/>screenshot / wait_change / register_points"]
    end
    subgraph 解析层
        D["TargetResolver<br/>element_id → Target"]
        C["TreeCache<br/>AX 树 + 视觉节点缓存"]
    end
    subgraph 执行层
        A["AxTarget<br/>AXUIElementPerformAction"]
        V["CoordTarget<br/>CGEventPost"]
        W["DomTarget<br/>Runtime.callFunctionOn"]
    end
    subgraph 采集层
        AX["AXProvider<br/>AXUIElement 递归"]
        SS["VisionProvider<br/>截图 + 多模态坐标登记"]
        CDP["CdpProvider<br/>DevTools Protocol"]
    end

    M --> D --> C
    D --> A
    D --> V
    D --> W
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
- `CoordTarget` 额外持有估算置信度与来源（多模态模型看图 / AX 边界投影）

两者可相互转换：`AxTarget` 可在执行失败时投影出 `CoordTarget`（取 bounds 中心）走降级。

## 4. 元素 ID 分配

ID 格式：`e<递增序号>`，会话内唯一，**跨刷新不复用**。

- 解析层维护 `element_id → Target` 映射，按 `(pid, window_id)` 隔离命名空间
- 多窗口同应用必须隔离，否则 `e3` 指哪个窗口的按钮无法确定
- 调用方持有过期 ID 时返回 `STALE_ELEMENT` 并附建议（重新取树）
- 默认 TTL 30 秒
- **刷新不复用编号**：每次刷新都把本次分配的 `e*` 整体平移到新的单调区间
  （`Resolver._ax_next[scope]` 只增不减），旧编号立即作废并报 `STALE_ELEMENT`
- 不复用的理由：provider 的 `_alloc_id()` 每次采集都从 `e0` 重新发号，
  若刷新时整表替换而编号可复用，旧 `e0` 就会「复活」并静默指向刷新后恰好排在第 0 位的元素——
  **元素顺序一变就点错东西且不报错**，比过期更危险（过期至少会拒绝执行）

三条 ID 通道各有归属，**过期语义必须一致**（否则「30 秒过期」对外就是空话）：

| 前缀 | 来源 | 归属记录 | 过期判定 |
|---|---|---|---|
| `e*` | AX 树 | `Resolver._by_scope[scope]` | `Resolver.resolve` 惰性判定 |
| `v*` | `register_points` | 同上（`register_coord`） | 同上 |
| `c*` | CDP DOM | `SayPilot._cdp_refs` | `_cdp_act` 显式判定（不走 resolver） |

`c*` 必须单独判：DOM 动作不需要 pid/window，但 `backendNodeId` 属于某个旧快照，
页面重渲染后可能已指向别的节点——拿旧句柄去点会命中错误元素且**不报错**。
两张表都在每次采集时按 TTL 清理（`_prune_ids` / `Resolver.prune_stale`），
否则长时间运行会只增不减。

**存活语义的不变量**（三者不可混用）：

- `v*` 跨采集存活：看图登记链路与 AX 采集无关，`load_ax` 只清旧 `e*`，不动 `v*`
- `e*` 跨刷新换号：每次 `load_ax` 重新发号，旧号立即 `STALE_ELEMENT`
- `c*` 在 `_cdp_refs` 且单独判 TTL，完全不经过 resolver 的命名空间

因此 `_id_scope` 只由 `_bind`（AX / `e*`）与 `register_points`（`v*`）写入，
`c*` 从不进入该表——两者命名空间天然不重叠，无需前缀互斥来兜底。

## 5. 主路径：AX 树

### 5.1 采集

从 `AXUIElementCreateApplication(pid)` 递归，采集属性：

`AXRole / AXSubrole / AXTitle / AXDescription / AXIdentifier / AXValue / AXEnabled / AXFocused / AXPosition / AXSize / AXActions`

注意：`AXPosition`、`AXSize` 返回 `AXValue` 包装，须用 `AXValueGetValue` 解包成 `CGPoint` / `CGSize`。

### 5.2 裁剪（树太胖必须压缩）

1. 深度上限 40，节点上限 3000（超出置 `truncated=true`）
2. 白名单角色才输出，见 `ROLE_MAP`
3. 透明容器（`AXGroup`、`AXLayoutArea`、`AXScrollArea`、`AXSplitGroup` 等）不输出自身，子节点提升到父级
4. 无 `title/description/value` 的叶子节点丢弃；但三类例外：`AXCell`/`AXRow` 没有自身文本，需把子节点文本折叠成 label；
   `AXSecureTextField`（密码框）往往既无 title 又无 value，按真实角色名保留；
   未映射到白名单的新角色（SwiftUI / Electron 变体）只要 `AXActionNames` 非空就保留，
   否则新增控件会在模型眼里凭空消失
5. **密码框的值必须整类抹掉**：`AXSecureTextField` 的 `AXValue` 是用户输入的真实字符（不是圆点），
   直接写进树等于把密码送进模型上下文与审计日志。保留元素（仍可 focus / 输入），值永不输出
6. `AXWebArea` 内部不展开（交由 CDP 通道），只保留占位节点
7. 应用根节点上的 `AXMenuBar` 整棵跳过（实测占 224/239 节点）；按 `AXMenuBar` 属性比对身份，不要按角色
8. **按 `window_id` 采集**：从 `AXWindows` 里用 `AXPosition/AXSize` 与 `CGWindowBounds` 精确匹配目标窗口，
   只遍历该窗口子树。访达全量 1544 节点 / 11.4s，按窗口降到 308 节点 / 0.6s

### 5.2.1 采集实现要点

- 单次 AX 属性读取是跨进程 IPC，实测 0.1~8ms 不等，必须**每个元素每个属性只读一次**（`_Builder._a` 缓存）
- **元素身份键必须用 `_element_key`，绝不能用 `id()`**。pyobjc 的包装对象每次读属性都会
  重新构造：实测同一底层元素两次 `AXChildren` 读到的 `id()` 相差数 GB，而 `==` / `hash()` 仍相等。
  两个受影响的字典：
  - `_children_idx`（跨父去重）：**真的失效**。同一元素从两个父到达时是两个不同包装，
    `id()` 不同 → 保护是空的。真机实测本机访达窗口无跨父复用（展开 1805 / 跳过 0），
    所以尚未被触发，但这是潜在指数爆炸的入口
  - `_attrs`（属性缓存）：**仍有效**。一次 `AXChildren` 返回的列表在递归里保持同一对象引用，
    `id(el)` 在单个元素的整个 `build_full` 调用内稳定
  - **更严重的是地址复用**：包装对象被回收后，新对象的 `id()` 可能落在同一地址上 ——
    此时 `id()` 键会**错误命中**另一个元素的缓存，把甲的 `AXTitle`/`AXValue` 当成乙的返回。
    这不是性能问题而是**数据正确性**问题（模型会看到一个张冠李戴的元素）。
    已用单测钉住：把 `_element_key` 退回 `id()`，`test_cache_does_not_leak_between_elements` 立即失败
  `_element_key` 直接返回元素本身（dict 先 hash 定位、再用 `==` 确认，碰撞不会误合并），
  查表代价 6.3us，远低于一次 IPC。不可 hash 的包装退回 `("id", id(el))`。
  守卫见 `tests/test_ax_element_key.py`
- 采集分两段：`build_full` 一次性拉取完整树（含 bounds/enabled/focused），`select` 纯内存做白名单裁剪。
  不要"边遍历边裁剪"——被裁掉的祖先仍在遍历路径上，IPC 一分省不掉
- **例外：子树结论已知的角色要在 `build_full` 里就停爬**（`_STOP_SUBTREE_ROLES`）。
  上一条的「省不掉」只对**祖先**成立：祖先被裁但子节点可能提升上来，必须爬。
  而 `AXWebArea`（整棵丢弃、只留一个占位节点）与滚动条族（`select` 直接 `return []`）
  的结论与子内容**无关**，爬了纯浪费。真机：Chrome 单窗口网页区域 5572 个元素
  （2985 `AXGroup` + 2407 `AXStaticText`）→ 4236ms；停爬后 94ms，输出 24 节点逐字段一致。
  新加角色入这个集合前必须确认 `select()` 对该角色的结论与子树无关，
  否则会静默吞掉内容（`tests/test_ax_stop_subtree.py` 里有等价性与容器反向守卫）
- 表格会跨行复用同一个 `AXUIElement`（图标、手柄），同一元素最多展开一次，否则指数级重复。
  这条依赖上文的 `_element_key`——用 `id()` 做键时它是空的保护
- 常量比较统一归一：`int(AXError) == 0`，不要直接和 pyobjc 的 NSObject 包装比较
- **必须给 AX 调用设超时**：默认的 AX IPC 是**无上限阻塞**的。应用卡死时（活动监视器全树采集
  实测 43s，无响应时更长）会一直占着 MCP 的工作线程（`anyio.to_thread` 每次工具调用一个线程），
  堆满线程池后整个服务无法再响应任何请求。`app_element()` 在应用根元素上调
  `AXUIElementSetMessagingTimeout(2.0)`，该属性**按元素生效并向下继承**，一次设置覆盖整棵子树。
  2s 的取值依据：正常应用单属性往返 < 10ms，留两个数量级余量；卡死应用则快速失败并把
  「应用无响应」如实报给调用方，而不是让对方等到超时也不知道发生了什么
- **超时必须覆盖订阅阶段**：``wait_change`` 的 ``timeout`` 只约束事件循环，
  约束不了 ``AXObserverAddNotification`` 这一次 IPC。所以 ``Observer.add_app()``
  也必须走 ``app_element()``，自己调 ``AXUIElementCreateApplication`` 就拿不到超时，
  卡死应用时会在「登记订阅」这一步无限阻塞

### 5.2.2 定向查询：只裁输出，不裁采集

树动辄几百节点，模型其实只关心「那个叫保存的按钮在哪」。`get_ui_tree(query=...)`
在服务端筛选。首次读取仍需采集窗口，后续查询在有效的 AX 快照里筛选即可。

语法：自由词（多个即 AND）+ 字段限定 `role=/label=/value=/id=/subrole=`，值可加 `"` `'` `[` `(`
包裹以容纳空格；大小写无关子串匹配，**不支持正则**（避免调用方给出一条灾难性回溯的表达式）。

裁剪规则：保留命中节点及其完整祖先链（否则 `e12` 会指向一棵没有路径的孤儿），
以及命中节点自身命中的子节点。三条必须做对的地方：

1. **编号原样保留，绝不重新编号**。`e*` 是句柄，重排会让调用方手里的旧号静默指到别的元素
2. **`node_count` 保留全量**。决策使用实际输出的精简节点大小，结合采集延迟和额外模型调用次数
3. **0 命中要显式说明**，附一条 `note` 指路（放宽词、去看 `channel`、或改 `force_vision`），
   而不是返回一棵空树让调用方自己猜

**为什么不在采集期按 query 剪枝**：`_Builder.select` 会把表格 `AXCell`/`AXRow` 的子节点文本
折叠成 label，采集期无法判断「这棵子树里有没有命中」，按角色预剪会静默吞掉命中项。
（能预剪的只有 `_STOP_SUBTREE_ROLES` 那类「结论与子树无关」的角色，见 5.2.1。）

四通道行为不同：AX / UIA 递归裁剪共用一套；CDP 在 `_flatten` 后是**扁平列表**，
祖先链概念不存在，只做一层筛选；视觉通道根本没有树，`query` 无法生效，
结果里写 `query_ignored` 说明，不静默忽略。

### 5.2.3 采集预算：三个可调上限

`query` 挑内容，`max_nodes` / `max_depth` / `text_limit` 限体积。三个都是**硬上限**，
`None` 表示用各通道历史常量（AX 3000 / 40 / 不截，UIA 4000 / — / 1000）。
默认值刻意不统一：两条通道的历史行为不同，把任何一个对齐到另一个都会让
老调用方的输出突变。

两个必须做对的地方：

1. **截断必须同时给原因**。只回 `truncated=true` 时调用方分不清该放宽深度还是节点数，
   调错一个就白白重采一次。`truncated_reason` 形如 `max_nodes=3000 已满` /
   `max_depth=40 已满`，写的是**参数名与实际生效值**，不是抽象描述
2. **文本截断必须带标记**。静默切一半会让模型以为值就这么长，
   于是基于半个值做判断。统一后缀 `……(truncated, N chars)`，AX 与 UIA 两侧一致

预算是**输出侧**的：裁剪发生在内存里的 `select` 阶段，采集仍是整棵。
所以收紧预算省的是 token 与传输体积，不是时间——想省时间只能用 `query`
搭配窄化 `window_id`，或直接 `force_vision=true` 换通道。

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

**结果三态**：`SUCCESS` / `REJECTED`（明确拒绝，可以降级）/ `UNCERTAIN`。
`kAXErrorCannotComplete`、`kAXErrorTimeout` 这类错误必须归入 `UNCERTAIN` 而不是失败：
应用侧可能已经执行完，再补一次降级点击就是重复提交、重复下单。`UNCERTAIN` 时
`dispatcher` 不降级、不重试，直接返回 `ok=true` + 「结果不确定，请重新观察后再决定」，
审计记 `uncertain`。

**密码控件不探不写**：`AXSecureTextField` 的值已整类脱敏，因此 `set_value` 能力也不探测、
不往节点的 `actions` 里报——能写进去的密码同样会进审计日志与模型上下文。UIA 侧
`IsPassword` 同理，`set_value` 分支直接返回 `PASSWORD_FIELD` 并指向 `type_text`。

### 5.5 变更等待（`wait_change`）

不使用固定 sleep——要么睡太久、要么睡不够。用 `AXObserver` 订阅窗口级通知，
阻塞到真变化或超时才返回，替代 `act` 之后那句无从估计的 `sleep`：

```python
act("e12", "press")                    # 点「搜索」
wait_change(window_id=360, timeout=2)  # 等结果刷出来
get_ui_tree(window_id=360)             # 重读，拿到新节点
```

**默认订阅集**：`AXTitleChanged` / `AXWindowResized` / `AXWindowMoved` /
`AXUIElementDestroyed` / `AXLayoutChanged` / `AXFocusedUIElementChanged`。
**刻意排除 `AXValueChanged`**：它在滚动、动画、光标闪烁时会连续触发，
「等第一次变化」会立刻误判为已完成。

三条实现要点：

1. **跑 run loop，不建线程轮询**：`AXObserver` 依赖 CFRunLoop 分发回调，轮询既不准又费 CPU。
   `run()` 用 `CFRunLoopRunInMode(mode, 0.05, True)` 分片推进，硬 deadline 保证超时是上限。
2. **回调只入队**：回调运行在 AX 分发线程上，在里面做 IPC 会死锁。只把
   `(notification, element)` 塞进列表，处理留给调用方。
3. **不支持的订阅跳过而非失败**：`AXObserverAddNotification` 返回
   `-25205 kAXErrorNotificationUnsupported` 是常态（每个元素支持的通知集不同），
   计 0 但继续尝试其余项；全部为 0 时才抛 `ACTION_UNSUPPORTED`。

**PyObjC 回调陷阱（实测，必须遵守）**：`AXObserverCreate` 要求的回调只能接受
**由 `objc.callbackFor(AXObserverCreate)` 新包装、且只用一次的**函数对象。

| 传法 | 结果 |
|---|---|
| 裸 Python 函数 | `TypeError: Callable argument is not a PyObjC closure` |
| 同一包装件第二次使用 | 同上 |
| `objc.callbackPointer(wrapped)` 得到的整数地址 | 同上 |
| `wrapped.pyobjc_closure`（PyCapsule） | 同上 |
| ctypes `CFUNCTYPE` 对象 | 同上 |

`objc.function(...)` 手工拼原型也不可行——它是抽象类型，实例化即 `TypeError`。
因此 `Observer` 每次构造都重新包装，并把包装件与 `pyobjc_closure` 都挂在实例上保活。

## 6. 兜底路径：视觉

### 6.1 触发条件

| 条件 | 判定 |
|---|---|
| 权限缺失 | `permissions.require_accessibility()` 抛 `PERMISSION_DENIED` |
| 树为空 | 根节点无子节点（`is_empty_tree`） |
| 树过瘦 | 节点数 < 5（`is_too_sparse`） |
| 明确声明 | 调用方传 `force_vision=true` |

降级是**自动的**，不需要调用方手动切通道；结果里用 `degraded_from="ax"` 与
`degraded_reason`（`PERMISSION_DENIED` / `AX_EMPTY` / `AX_TOO_SPARSE`）标明原因。
过瘦时还会把 AX 结果挂到 `ax_fallback_tree` 一并返回，让模型仍有窗口 bounds 可参照。

### 6.2 坐标闭环（关键）

```mermaid
flowchart LR
    A["目标窗口 windowID"] --> B["CGWindowListCopyWindowInfo<br/>取 kCGWindowBounds (逻辑坐标)"]
    B --> C["screencapture -l windowID -x<br/>输出 PNG"]
    C --> D["scale = pixel_width / bounds.width"]
    D --> E["多模态模型看图给出坐标"]
    E --> F["逻辑坐标<br/>x = bounds.x + px / scale"]
    F --> G["注入前校验点落在 bounds 内"]
    G --> H["校验目标窗口为前台"]
    H --> I["CGEventPost 点击"]
```

必须处理的两个偏差源：

1. **Retina 缩放**：截图是物理像素，事件是逻辑坐标。scale 由截图实际宽度反推，**不得假设固定 2.0**（外接屏缩放档位会产生 1.5 等非整数倍率）
2. **多屏与负坐标**：副屏原点可能为负，窗口 bounds 必须实时取自 `CGWindowListCopyWindowInfo`

实现中 `Capture.pixel_to_logical()` 封装换算，`verify_scale()` 验证两件事：宽向与高向 scale 是否一致（不一致说明截图期间窗口尺寸变了），以及**宽向像素数是否等于高向 scale × 逻辑宽**（容差 ±2px）。

第二条是 2026-12-12 真机发现后补上的：`screencapture -l` 在窗口刚被程序化改过尺寸、阴影状态还没重排完时会把窗口边缘一起拍进来，表现为像素宽多出一截而高不变。实测文本编辑窗口 523pt：CG 直取 1046px，子进程 1106px（左 60 列含非透明边缘像素）。`scale = 1106/523 = 2.115`，图上每个像素对应的逻辑距离缩水 5.4%、原点右移 30pt。纯相对阈值（5%）能拦住这个例子，但它对宽窗口太松：同一个 60px 补边落到 1680pt 的窗口上只有 1.8%，会被当成「非整数缩放」放行。加法偏差不随窗口宽增长，所以必须**按像素**判，不能用相对阈值兜。

两条判据都失败时一次报全：`截图宽度 1106px 与窗口逻辑宽 523pt × 倍率 2.000 相差 +60.0px（允许 ±2.0）；宽向 scale=2.115 与高向 scale=2.000 不一致`。这样调用方既知道宽度不对，也知道比例不对。

**几何硬约束（fail-closed）**：比例自洽还不够——窗口只有一部分在屏内时，截出来的是屏内那部分，
而 scale 仍按完整逻辑宽算，整张图的坐标被系统性放错比例，且偏移量随离屏距离线性增长。
所以 `capture_window` 在截图**之前**用 `screens.fit_rect` 判断窗口是否完整落在一块显示器内，
结果写入 `Capture.geometry_ok` / `geometry_note`；`coordinate_problem(cap)` 把两道判定
（`geometry_ok` + `verify_scale`）合成一个「这张图能不能用来换算坐标」的结论。
`screenshot`、视觉降级、`register_points(pixel=true)` 都在把图或坐标交给模型前过它，
不通过则删临时文件并报 `OUT_OF_BOUNDS`。**不返图**而不是「返图标红」：模型看不到图是
裁过的，它只会照着给坐标，`ok=false` 字段被忽略是常态。

### 6.3 视觉节点化：坐标登记而非内建识别

视觉通道把指定窗口或局部区域的图片交给支持图片输入的模型。纯文本模型使用语义节点。
语音识别和朗读由独立的语音组件处理，模型无需支持音视频输入或语音合成。

所以本服务只负责两件事：

1. 把截图作为**真正的图像内容**（MCP `Image`）返回，并附 `coordinate_system`：
   `window_bounds` / `image_bounds` / `pixel_size` / `scale` / `formula = global = image_bounds.origin + pixel / scale`。
   `get_ui_tree` 降级到视觉时直接返回 `[Image, 元数据]`：图片随结果一次到位，
   模型不需要再调一次 `screenshot`（两跳且容易断）。内部字段 `image_path` 只用于传输，
   工具层把它换成 `Image` 后从元数据里剔除——同时给路径与二进制会让模型困惑该用哪个。
2. 提供 `register_points`，把模型给出的坐标登记成 `v*` 元素（`kind="coord"`、`channel="vision"`），
   与 AX 元素共用 ID 空间与树输出格式，`act(element_id)` 无需知道目标是 AX 还是坐标。

登记时的防御性处理：

- 只给 x/y 时按 `DEFAULT_POINT_RADIUS = 12pt` 造一个小框，点击落点就是那个点
- 越界框**收缩**进窗口（贴边按钮是常态），完全在窗口外才抛 `OUT_OF_BOUNDS`
- 普通窗口越界点进入 `rejected`。使用原图编号时，任一点超出原图范围会整批拒绝
- 模型自报的 role 不能盲信：非法值退化为 `Role.UNKNOWN`，避免污染危险语义判定
- `pixel=true` 搭配 `capture_id` 直接使用原图坐标与比例，局部图片不允许按整窗重新换算

### 6.4 安全检查（四道）

坐标注入是系统级输入，必须比主路径更保守：

1. **危险语义拦截**：label 命中 `policy.DEFAULT_RULES`（delete/submit/pay/删除/提交/支付…）时默认抛 `RISKY_BLOCKED`，需 `allow_risky=true`。规则可由 `~/.config/say-pilot/risky.json` 增量叠加，详见 6.5
2. **边界校验**：注入前**重新读取**窗口 bounds（不信任截图时的缓存），点必须落在窗口矩形内（含 2pt 内缩）；再检查该点落在某块**真实显示器**上（副屏斜挂时屏幕间有空隙，落进去的事件会被系统静默丢弃）。
   `drag` 需对**终点做同样的两道校验**：只校验起点时，「从窗口内拖到屏外空隙」会静默丢掉后半段轨迹，
   结果是元素被拖到半路就松开，而且不报错
3. **前台校验**：`quiet=false` 时目标窗口必须是前台窗口，否则事件会落到其他应用
4. **安静校验**（`quiet=true`，默认）：见 6.4.1——判据是「这次动作会不会**改变**当前前台」，而不是「目标是不是前台」

另外：`CGEventPost` 只发送一对 down/up，中间不插入其他事件；完整记录注入点用于审计。

#### 6.4.1 安静模式：`quiet` 默认开启

工具被 agent 调用时，用户往往正在电脑上干别的。抢焦点弹窗、把窗口拉到最前，都是产品缺陷。
所以 `act()` 的 `quiet` 默认 `True`：**不打扰优先，做不到就明确报错**，由调用方显式传
`quiet=false` 才算授权。

判据是「**这次动作会不会改变当前前台窗口**」，不是「目标窗口是不是前台」：

| 情况 | 判据 | 结果 |
|---|---|---|
| AX 语义动作（press/set_value/focus/increment/decrement） | 走 IPC，不投事件 | 放行 |
| `activate`（AXRaise） | 只在本应用内提窗口，不切前台应用 | 放行（但 AXRaise/AXFocused 的**返回码必须检查**：真机 `AXHelpTag` 两者全拒却曾报 ok） |
| CDP 动作 | 浏览器进程内跑 JS | 放行 |
| `click`/`right_click`/`middle_click`/`double_click`/`triple_click`/`scroll`/`drag`/`type_text`/`key_press`，目标已是前台 | 不改变前台 | 放行 |
| 同上，目标在别的应用 | 必须切台 | `NOT_QUIET_CAPABLE` |
| 同上，**没给 `window_id`** | 无法证明目标是前台 | `NOT_QUIET_CAPABLE` |
| 同上，`quiet=false` | 调用方已授权 | 交给旧的 `NOT_FRONT_WINDOW` 校验 |

为什么不用「切台后还原」（记录原前台 → 切过去 → 动作 → 切回）：切换期间仍会闪屏抢焦点
0.3~0.8s，正在打字的用户会丢按键，且原窗口的焦点位置无法完全还原。**打扰已经发生了**，
还原只是让日志看起来漂亮。

两个刻意设计的细节：

- **拒绝时不留任何注入痕迹**。闸门在 `coords.execute()` 之前、也在显示器校验之前——
  两者都成立时，「不会为你切台」是根因，「点不在屏幕上」只是症状。
- **降级链路也要过闸门**。AX 的 `press` 失败会退化成 `click`（而 `click` 要前台）。
  闸门必须在**换掉动作名之前**判定，错误消息里保留原动作名（`press`），否则调用方会以为
  自己误发了 `click`，排查方向完全跑偏。退化成 `focus → activate`（纯 IPC）时可以继续，
  但结果 `detail` 必须写明「AX focus 失败，已降级为 activate」。

### 6.5 注入可观测性与安全策略

**变化校验**（`verify=true`，默认关闭）。坐标注入失败是无声的：动作返回 `ok`，界面却没动。
实现是「动作前拍基准 → 动作后拍 → 降采样 48×48 → 逐像素比亮度」，结论写进
`ActionResult.change`。**AX 语义动作与坐标注入共用同一条路径**：早期版本在 AX 成功分支
直接 `return`，`verify` 被静默丢弃（`change` 恒为 `None`），调用方无法区分「校验通过」与
「根本没校验」。三个关键取舍：

- 不引入图像库。走系统自带 `sips` 降采样成 TIFF，解析 IFD 取像素条。
  **不能取文件尾部**：sips 会在尾部附 3.3KB ICC profile，取尾部会让任何两张图都「没变化」且不报错。
- 「没变化」**只标注 `suspect: "no_visible_change"`，不抛错**——抛错会诱发重复点击危险按钮。
- 「截图失败」（`unknown=True`）与「确实没变」严格区分，前者不能作为失败依据。
- 粒度上限：48×48 抓不住逐行文字小改动，也识别不了变化发生在别的窗口。要文本级校验就回到 AX/CDP 读数。

**危险清单**（`policy.py`）。基线静态、不可关闭，用户只能叠加：

- 合并顺序：builtin → `~/.config/say-pilot/risky.json` → `$SAY_PILOT_RISKY_FILE` → 显式传入
- 文件不存在就跳过；**存在但 JSON / 正则非法必须报错**（静默失败最危险）
- 英文词走词边界（`send` 不命中 `sender`），中文走子串（无词边界可用）
- `allow` 白名单精确匹配、优先级最高；`取消删除` 这类需要显式列入
- **不学习**：行为漂移无法向用户解释，「昨天能点今天点不了」是最难排查的故障

**多屏坐标系**。三套：全局逻辑（CGEvent / 窗口 bounds）、显示器逻辑 bounds（副屏 origin 可为负）、
物理像素（= 逻辑 × 该屏 scale）。per-display scale 用「像素宽 ÷ 逻辑宽」反推，
**不能用 `NSScreen.backingScaleFactor`**（多屏混用时按主屏取值）。

窗口归属按**相交面积**排序（`screens.displays_for_rect`），不能取「中心点所在那屏」：中心点可能落在
两屏之间的空隙里，也可能在副屏上而窗口大部分在主屏上。`describe_rect` 把归属与 scale 一并写进视觉通道输出，
跨屏且 scale 不同时明确警告「边界处会有误差，建议分窗口操作」——单一 scale 在混合 DPI 下永远错一半。

**审计日志**（`audit.py`）。桌面上没有 shell history：注入的 CGEvent 不留任何痕迹。
一旦出现「谁把订单提交了」，没有持久记录就只能靠猜。因此每个写操作都落一行 JSONL：

- macOS：`~/Library/Caches/say-pilot/audit.jsonl`
- Windows：`%LOCALAPPDATA%\say-pilot\audit.jsonl`
- 任何平台都可用 `SAY_PILOT_HOME` 整体改写缓存根目录（审计、截图、规则副本都在它下面）

- `attempt` 在分发**前**写入：被安全闸门拒绝的动作同样要留痕，「尝试过但被拦下」在合规审计里与「执行成功」同等重要
- 结果补记为 `done` / `blocked`（`SayPilotError`）/ `error`（未预期异常）
- `set_value` / `type_text` 的 `value` 一律写 `<redacted>`：审计要记「做了什么、对哪个元素」，不记「输入了什么」
- **记账不能影响动作**：任何写入异常都被吞掉（目录只读、磁盘满、编码错误）；
  8MB 轮转为 `.1` 只保留一代，不做归档压缩

早期版本写死在 `~/.cache/say-pilot/`（XDG 惯例）：它在 macOS 上违反平台惯例，
在 Windows 上更会在用户目录里硬造一个隐藏的 `.cache` 文件夹。迁移后旧目录里的历史
记录不会自动搬过来，需要时手动合并。

**截图缓存**。每张 Retina 窗口图动辄 2~20MB，默认目录只有一个，不清就只增不减。
`capture_window` 每次截图前先调 `prune_shots`：TTL 600s（远长于 `v*` 句柄的 30s 生命周期）、
单次最多删 20 个（避免在巨大缓存目录里变成长时间遍历），**只删自己产生的 `win*` 文件**——
`out_dir` 可能被指向公共目录，不能去删别人的文件。

TTL 单独用不够：连续看图的会话里每张图都是「刚刚生成」，600 秒内能攒上百张 Retina 原图。
所以再加一条**硬水位 `SHOT_MAX_FILES = 200`**：超了就按 mtime 从旧到新删，与 TTL 共用同一个
单次批量上限。两条实现约束：

1. **全目录扫描，不看前 N 个**。`iterdir` 顺序由文件系统决定，只看头部会让最老的一批永远轮不到被删
2. **按 mtime 排序再删**，水位清理要的是「最旧优先」，目录顺序不代表年龄

## 7. 浏览器页面通道（CDP）

Chrome 的网页内容在 AX 树里表现为单个 `AXWebArea`（Windows 上是一个 `Document` 节点），
内部节点读不到。此时走 CDP，优先级 **`cdp > uia > ax > vision`**：

| 通道 | 能力 |
|---|---|
| `Accessibility.getFullAXTree` | 与 AX 同构语义树（主数据源） |
| `DOM.getBoxModel` | 逐节点补 bounding box（限 `MAX_CDP_NODES = 3000`，文本占后半配额） |
| `DOM.resolveNode` + `Runtime.callFunctionOn` | DOM 层点击 / 赋值 |

### 7.1 端点发现

扫描 `9222~9225`，**同时探测 IPv4 与 IPv6 回环**。两个实测坑：

- Chrome DevTools **只监听 `[::1]`**，日志里 `bind() to 127.0.0.1` 直接报 `Address already in use`；
  `http://127.0.0.1:9222/json/list` 返回 404，`http://[::1]:9222/json/list` 才正常。
- WebSocket 握手的 `Host` 头对 IPv6 **必须带方括号**：`Host: [::1]:9222`。
  写成 `Host: ::1:9222` 会得到 `HTTP/1.1 500 Internal Server Error`。

端口全部不通时 **静默退回语义树**，不让 `get_ui_tree` 失败——浏览器没开调试端口是常态。

CDP 的优先级位置比「先 AX 后兜底」更重要：Windows 上 `can_accessibility()` 恒为假，
若把 CDP 判定放在「平台没有 AX → 返回视觉」之后，它永远跑不到（开调试端口的浏览器
也只能拿到一张截图）。而 CDP 恰恰是绕开 Windows 桌面边界（注入要求前台、截图要求
那块桌面可见）的唯一通道，所以这一步必须在两个平台判定**之前**。

### 7.2 树还原的两个降级

CDP 的 `Accessibility.getFullAXTree` 是扁平数组（`nodeId` / `childIds`），且 `name` 常是
`{"type":"computedString","value":""}`、`role` 是 `{"type":"role","value":"none"}`。
直接映射会得到满屏 `Unknown 'None'`，因此：

1. **叶子有名字 → `Role.TEXT`**：未映射角色 + 有可读名 + 无子节点，说明它是文本。
2. **透明容器提升**：`Role.UNKNOWN` 且存在带名字的子节点时，不分配 `c*` 编号（不可操作），
   只作为结构层级保留，避免浏览器包装层污染输出。

### 7.3 动作语义

CDP 节点的 ID 前缀 `c*`。`act('c0','click')` 在页面内 `scrollIntoView()` + `click()`；
**`focus` 与 `click` 严格分开**：`focus` 只调 `this.focus()`，不可聚焦时报 `ACTION_UNSUPPORTED`，
**绝不退化成 `click`**。两者副作用不同：click 可能提交表单 / 跳转链接，
「只想把焦点移过去」变成「点了一下」是不可接受的语义漂移。同理 `click` 也不会退化成 `focus`——
点了没反应比没点更让人迷惑。

`type_text` 设 value/textContent 后派发 `input` / `change`（受控组件必需）。

`right_click` / `double_click` / `scroll` 同样在页面内派发：右键发 `contextmenu`（`button: 2`，
不能用 `click()`，后者只产生主键语义）；双击发两次带 `detail` 的 `click` 再补 `dblclick`；
滚动先判定目标是否真在可视区内（`getBoundingClientRect` 与视口/祖先相交），只有看不见时才
`scrollIntoView({block:'center'})`；随后找最近的可滚祖先（`overflow` 为 `auto`/`scroll`，元素本身不可滚时
先回退到 `parentElement`，因为无障碍树里的文本节点 `backendDOMNodeId` 指向 `#text`，而 `#text` 没有
`scrollIntoView`），用 `scrollTo({top, behavior:'instant'})` 滚一步（步长取可视区 0.8 倍），
再回读位置：没位移就报 `AT_EDGE`（终态，不假装成功）。两个约束都源自实测：
两参数 `scrollBy` 在页面设了 `scroll-behavior: smooth` 时只启动动画，立即回读会把动画未起步误判成到边；
而无条件 `scrollIntoView({block:'start'})` 会把容器拉回顶部，连续滚动永远到不了底。

`middle_click` 与 `triple_click` **刻意不在本通道实现**：DOM 派发的 `auxclick` 不会打开新标签页，
三击也选不中整行（浏览器原生行为不在 JS 事件层复现），做一个「看起来支持」的动作名，
会让调用方误以为链接已用中键打开过。传 `c*` 会被明确拒绝，并提示改用 `window_id` 走坐标注入。

**DOM 层动作不产生系统级输入事件**，因此不需要前台校验；代价是它绕过了 dispatcher 的
四道校验。这是有意的：那道校验保护的是"往屏幕某个像素点注入鼠标事件"的风险，而 DOM 动作
不投事件，不涉及坐标。

### 7.4 句柄必须绑定页面

`backendNodeId` 只在**它所属的页面**内有效，而 `act` 阶段是重新建连的。
因此 `_cdp_refs[eid]` 必须同时存下 `port` / `target_id` / `created_at`：

- 按 `target_id` 精确匹配页面；页面已关闭报 `WINDOW_NOT_FOUND`（附「重新取树」建议）
- `target_id` 缺失且不止一个页面：报 `UNRESOLVABLE`，**不猜第一个**。
  猜错的后果是点击打到另一个标签页，而且不会有任何报错——用户只会看到「app 乱点」
- 句柄同样 30 秒过期，过期报 `STALE_ELEMENT`（与 `e*` / `v*` 一致）

> [!IMPORTANT]
> CDP 的 `bounds` 是**页面 CSS 像素、原点在页面**，不是屏幕全局逻辑坐标，不能直接喂给坐标注入。

### 7.5 节点 `actions` 的推断边界

AX 与 UIA 的 `actions` 是**实探**出来的（`AXUIElementCopyActionNames`、UIA 四个 Pattern 逐个
`IsPatternAvailable`）。CDP 没有这条路：`Accessibility.getFullAXTree` 的属性集里既没有
`clickable` 也没有动作名，只有 `focusable` / `disabled` / `readonly` / `editable` 这类**状态位**。
因此 CDP 侧只能「按角色 + 属性推断」，`_cdp_actions(role, props)` 的规则是：

| 条件 | 动作 |
|---|---|
| `disabled is True` | 一个都不报（点了没反应，报出来只会让模型重试） |
| 角色 ∈ `_CDP_PRESSABLE_ROLES`（button / checkbox / radio / menu_item / link / tab / row） | `press` |
| `focusable` 为真（属性缺失时退回角色白名单 `_CDP_FOCUSABLE_ROLES`） | `focus` |
| 角色 ∈ `_CDP_EDITABLE_ROLES`（text_field / text_area）且 `readonly` 不为真 | `type_text` |

`has_action` 与 `actions` **同源**（`bool(node.actions)`），不再单独看 `focusable`——
可聚焦不等于 `act` 有事可做，两者不一致会让模型拿到一个「标着可操作但调什么都被拒」的节点。

三条刻意不报的边界：

- **不报 `set_value`**：`_CDP_ACTIONS` 里没有它，`act('c0','set_value')` 会直接
  `ACTION_UNSUPPORTED`。DOM 侧赋值统一走 `type_text`（设 value + 派发 `input`/`change`）。
- **不报 `click`**：那是坐标注入的动作名，走 dispatcher 与前台校验，不属于本通道。
- **`DROP_DOWN` 不报 `type_text`**：`type_text` 是「直接设 value + 派发事件」，对原生
  `<select>` 只会改到不可见的 value，对自绘 combobox 可能完全不生效。

同理 `SLIDER` / `CELL` 不进 `_CDP_PRESSABLE_ROLES`：CDP 侧没有 `Increment`/`ScrollIntoView`
这类语义实现，点击一个滑轨只会落在当前点上。

> [!NOTE]
> 已真机核对（headless Chrome + 独立 profile，37 节点测试页）：按钮 `['press','focus']`、
> 文本框 `['focus','type_text']`、只读文本框 `['focus']`、`<select>` `['focus']`、
> 禁用按钮与纯文本**无 `actions` 字段**；`press` 确实触发了页面 `click` 监听器，
> `type_text` 确实改到了 `input.value`，只读框未被污染。

## 8. 通道选择决策

```mermaid
flowchart TD
    A["解析 element_id"] --> P{"前缀?"}
    P -->|"c*"| Q["CDP DOM 动作"]
    P -->|"e* / v*"| B{"Target.kind"}
    B -->|ax| C{"动作属于语义集?"}
    C -->|是| D["AX 语义动作"]
    C -->|否| E["投影为 coord 降级"]
    D -.执行失败.-> E
    B -->|"coord"| N{"quiet 闸门"}
    N -->|"需切台"| Z["NOT_QUIET_CAPABLE"]
    N -->|"放行"| F["危险语义 / 边界 / 显示器校验"]
    E --> N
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
| `get_ui_tree` | `pid?`、`window_id?`、`query?`、`region?`、`strategy?`、`for_action?`、`compact?`、`refresh?`、`force_vision?`、`max_dimension?`、`max_nodes?`、`max_depth?`、`text_limit?` | 默认 `tree`，`compact=false` 返回 `roots`，图片返回 `[Image, 元数据]` |
| `act` | `element_id`、`action`、`value?`、`allow_risky?`、`verify?`、`quiet?` | 结果 + 通道 + `degraded` + `injected_point` + `change` |
| `quick` | `text`、`pid?`、`window_id?`、`allow_risky?`、`quiet?`、`verify?` | `matched` + 命中时的意图、动作、窗口与执行结果；未命中不产生副作用 |
| `act_sequence` | `steps`、`allow_risky?`、`verify?`、`quiet?`、`stop_on_error?`、`observe_window_id?`、`observe_query?` | `ok / executed / total / stopped_early / steps / elapsed_ms`，可选 `snapshot` |
| `voice_listen` | `max_seconds?`、`language?`、`execute?`、`allow_risky?` | `transcript` + `matched` + 命中时的执行结果；未命中时 `needs_model=true` |
| `screenshot` | `window_id`、`fmt?`、`max_dimension?` | 图片 + `capture_id` + 逻辑 bounds + `scale_check` |
| `wait_change` | `pid?`、`window_id?`、`timeout?`、`notifications?` | `registered / timed_out / count / changes` |
| `register_points` | `window_id`、`points`、`pixel?`、`capture_id?`、`max_dimension?` | `v*` 编号 + `rejected` |

每个工具都声明了 `ToolAnnotations`：`permissions` / `list_windows` / `get_ui_tree` 为
`readOnlyHint + idempotentHint`；`act` / `quick` / `act_sequence` / `voice_listen` 标
`destructiveHint`（它们会真的把键鼠事件或语音触发的动作投进系统，且不幂等）；
`screenshot` / `wait_change` / `voice_listen` 标 `openWorldHint`（结果取决于当时的
界面或语音输入状态）；`register_points` 可写但不具破坏性。

`get_ui_tree` 的 `max_nodes` / `max_depth` / `text_limit` 是**输出侧**预算，默认值等于
各通道历史常量（AX 3000/40/不截，UIA 4000/—/1000）。被裁时除 `truncated=true` 还有
`truncated_reason`（`max_nodes=3000 已满`），直接指明该放宽哪个参数。

`act` 的 `action`：`press / set_value / focus / increment / decrement`（语义）与
`click / right_click / middle_click / double_click / triple_click / scroll / drag / type_text / key_press`（注入）。
`scroll` 在 Windows 的 UIA 目标上会先走 `ScrollPattern`（语义，见下方参数表后的说明），失败或不可滚时才落到注入。

> [!IMPORTANT]
> `screenshot` 的 `fmt` 是**白名单**：`png / jpeg / jpg / tiff`。`fmt` 会被拼进输出文件名，
> `png/../../x` 这类值能把图写到目录之外，而 screencapture 对非法 `-t` 只返回 exit=1 且不落盘
> （错误信息为空），调用方会看到「截图输出为空」并被误导去查屏幕录制权限。
> 另注意 `tiff` 作为 MCP `Image` 会被推断成 `application/octet-stream`，模型看不到图，
> 只适合本地留存。

`action` 与通道的关系不是「元素是什么通道就只能用什么动作」：`click` / `drag` / `scroll` 这类
**鼠标注入动作对 AX 元素同样合法**（典型场景：某个控件 `AXPress` 无响应，需改用真实鼠标点），
实现上会先投影成坐标目标再走注入通道，且**不标记 `degraded`**——那是「AX 坏了」的意思，
而这里只是动作本来就不在 AX 实现。反过来，`press` 与 `click` 不会互相顶替：前者走 IPC
（不需前台、不产生事件），后者走事件流（需前台），副作用不同。

注入类动作的参数约定：

| action | value | 说明 |
|---|---|---|
| `click` / `right_click` / `middle_click` | — | 左键 / 右键上下文菜单 / 中键（`kCGEventOtherMouseDown/Up` + `kCGMouseButtonCenter`） |
| `double_click` / `triple_click` | — | 连击 2 / 3 次（`kCGMouseEventClickState` 从 1 递增到 2 / 3） |
| `scroll` | `up` / `down` / `left` / `right` / `方向:格数` | 先 `move()` 再滚；缺省 `down` |
| `drag` | `"x,y"` | 终点必须是**全局逻辑坐标**（与 `list_windows` 的 bounds 同系），不提供相对位移 |
| `key_press` | `cmd+shift+t` | 修饰键按 `+` 分隔；连续 `++` 之间的空段视为字面 `+` |

`scroll` 是唯一会**按通道改变实现**的注入动作：目标在 UIA 通道上且控件实测可滚时，
走 `ScrollPattern`（纯 IPC、不要求前台、无需 `quiet=false`），参数仍由同一个
`parse_scroll` 解析，所以 `down:3` 在两条路径上含义一致；控件不可滚、语义调用失败且
`quiet=false` 时才投影成坐标目标做滚轮注入。`AT_EDGE` 在任何情况下都不投影——
边界不是注入能解决的问题，投影只会再撞一次边界。AX 侧没有语义等价物，`scroll`
在那里始终是注入动作。

中键与三击各自有一条不出现在参数表里的实现约束：

1. **中键不能靠左键事件改 `buttonNumber`**：`CGEventCreateMouseEvent` 会把按钮号写进
   `kCGMouseEventButtonNumber`（读出来确实是 2），但事件类型仍是 `kCGEventLeftMouseDown`，
   而系统按**类型**派发。必须用 `kCGEventOtherMouseDown/Up`。按钮名走白名单校验——
   原实现是 `left if button == "left" else right`，任何拼错都会静默变成**右键**，
   而右键菜单是有副作用的界面变化。
2. **连击靠 `clickState` 递增，不能拆成多次独立 `click`**：宿主用 `clickState` 区分连击，
   两次独立单击只得到两个 `1`，三击选整行/整段会静默失效。同一序列里 Down/Up 都要带同一个
   `clickState` 值。

两条均已真机验证：用 `CGEventTap` 被动监听系统事件流（不是看返回值），三击实测序列为
`Down/Up 各三次，clickState = 1,2,3`，中键实测为 `OtherMouseDown(25) / OtherMouseUp(26)`
且 `buttonNumber == 2`，全程无左键事件混入。

注入类的两个必须遵守的实现约束（均来自真机缺陷）：

1. **修饰键双写**：`CGEventSetFlags` 与真实按下修饰键必须同时做。前者给 Chromium/Electron
   一类靠 flags 分发快捷键的运行时；后者给看物理按键状态的 WebKit 输入框。
2. **参数校验全部前置**：先把组合键/滚动量完全解析完，再发第一个事件。原实现先按修饰键再解析主键，
   解析失败会让修饰键卡在按下状态，整个系统键盘失灵。

滚动另外两条：滚轮事件不带坐标（作用对象是指针下方视图），且合成事件必须带
`kCGScrollWheelEventScrollPhase` 手势相位（`Began → Changed → Ended`）与 `IsContinuous`，
否则会被 macOS 事件路由丢弃（实测首个事件 100% 丢失、后续方向随机）。原生符号约定负值 = 向下，
对外 API 取反一次，保证 `dy > 0` = 向下。

拖拽（`drag`）的三条约束，每一条都对应一种「返回 ok 但什么都没发生」：

1. **按下后必须先小幅移动**再走大位移。原地按住不动直接跳终点，Finder 与部分 AppKit 控件会判成 click
2. **拖拽帧必须用带按键状态的移动**。macOS 用 `kCGEventLeftMouseDragged`，不能用 `MouseMoved`（不带按键状态，宿主不进入拖拽循环）。Windows 用 `MOUSEEVENTF_MOVE`（按键仍按下），且 `MOUSEEVENTF_ABSOLUTE` 的坐标空间是 0..65535 而**不是像素**：直接塞像素会把整条轨迹塌到屏幕左上角；且它单独使用时只映射主屏，必须同时带 `MOUSEEVENTF_VIRTUALDESK` 并按虚拟桌面换算，才能与 `_win_move` 的 `SetCursorPos` 同系（2026-12-12 走查发现并修正）
3. **抬起用终点坐标**。用按下点抬起会让应用算出一条回退轨迹，结果「拖了又弹回原处」

macOS 真机验证（文本编辑文档内，`TextArea` 中心 → 左移 180pt）：返回值 `ok`，305ms，
`detail="drag (470.0, 269.0) -> (290.0, 111.0)"`，回读 `AXSelectedText` 从 `''` 变成跨两行的
一段文本——证明宿主进入的是拖拽选区而非单击。（注：`injected_point` 是**起点**，detail 里的第二个
坐标才是终点；`TextArea` 的 AX bounds 覆盖整篇文档，起点会被钳制到与窗口交集内。）

**起点是元素中心，不是调用方给的坐标**——这是 `drag` 的第四条隐性约束，也是唯一一条
**该用 `v*` 而非 `e*`** 的场景。AX 边界由控件自己决定：文本区的 bounds 是整篇文档，
元素中心落在文本可视区之外的空白处，此时拖拽轨迹整段落在没有文字的位置，
返回值仍然是 `ok`，但选区为空。真机对比（同一 `TextArea`，文本
`alpha beta gamma delta epsilon zeta`）：

| 目标句柄 | 起点 | 回读 `AXSelectedText` |
|---|---|---|
| `e1`（AX 元素） | 元素中心 `(438.5, 330.5)` | `''` |
| `v0`（`register_points` 登记 `(187, 173)`） | 登记矩形中心 | `"lpha beta gamma delta epsilon zeta"` |

所以在设计上 `drag` 不接受起点参数是对的（起点的语义归属是「目标元素」，由 bounds 决定），
但 README 必须给出「要精确控制起点就先用 `register_points` 降级成 `v*`」这条路，
否则调用方会误以为 `drag` 根本选不中文本。

### 文本输入的特例

`type_text` 无法用键盘事件模拟（中文、emoji、复杂输入法均失效），实现走**剪贴板粘贴**（`pbcopy` → Cmd+V），并在 `finally` 中按快照还原。

**Windows 侧必须先校验焦点归属**：`type_text` 走 `SendInput` 全局事件流，落点是**当前焦点控件**，
不是 `target`——窗口在前台并不能证明焦点就在这个输入框里。同窗口里还有另一个输入框、焦点停在
按钮上、甚至焦点在别的应用，文本都会打进去。所以 Windows 上注入前先用 `focus_state()`
（`GetGUIThreadInfo`）取焦点控件，按四条判据拒绝：焦点不在目标窗口内；焦点控件不是要输入的元素；
焦点不是 Edit/Document 或只读；完全没有焦点信息时只有窗口内**唯一**可编辑控件才放行。
**不做「写第一个」**。macOS 侧不需要这一步：AX 语义动作自带焦点校验，而 macOS 的 `type_text`
路径本就要求目标已 focused。

还原**不能用 `pbpaste`**：它只读纯文本，剪贴板里是图片/文件/富文本时返回 0 字节，
再拿这 0 字节 `pbcopy` 回去，就把用户的图片换成一坨空文本——静默的数据丢失。

正确做法是 `NSPasteboard.pasteboardItems()`，但**不能**照文档写 `item.copy()`：
`NSPasteboardItem` 没有 `copyWithZone:`，真机上调它会抛 `NSInvalidArgumentException`
（`-[NSPasteboardItem copyWithZone:]: unrecognized selector`），整个快照函数进 except
返回 `None`，而还原对 `None` 的处理是「什么都不做」——于是每次 `type_text` 都把用户的
剪贴板永久换成了粘贴的文本。实测：写入哨兵 → `type_text` → 哨兵消失。
正确实现是按 UTI 逐个 `dataForType:` 深拷贝成 `(uti, bytes)`，还原时用
`NSPasteboardItem` + `setData_forType:` 重建。

还原的**时机**同样关键：`Cmd+V` 只是把请求投进目标应用的事件队列，应用随后才去读剪贴板。
发完立刻还原，应用读到的是旧内容——表现是「`type_text` 返回 ok，一个字没进去」。
真机实测（文本编辑、冷启动进程）：还原前不等待，连续 4/4 次丢失；等待 0.02s 起稳定落地。
因此 `PASTE_RESTORE_DELAY_SEC = 0.08`，代价是每次粘贴多 80ms。

快照本身没拿到（`None`）时**什么都不做**：宁可留下我们写入的文本（可撤销），
也不能用空内容覆盖用户的剪贴板。

## 10. 权限与运行时

macOS 14 需要两项 TCC 授权：

| 权限 | 用途 | 缺失表现 |
|---|---|---|
| 辅助功能 | AX 读写、事件注入 | `AXIsProcessTrusted()` 为 false，AX 树为空 |
| 屏幕录制 | `screencapture` | 截图全黑/输出为空 |

启动时主动探测（`permissions.inspect()`）并明确报错，不静默降级。

Windows 没有 TCC：`accessibility` 恒为 false 表示**系统没有这套接口**，不是未授权。
所以这里的 `ok` 按平台分开算——macOS 是「AX 且截图」，Windows 是「UIA 或截图」，
否则一个恒假值会把 Windows 判成完全不可用。

> [!IMPORTANT]
> TCC 授权绑定二进制路径。更换 Python 解释器、重建 venv、或升级依赖导致解释器路径变化，都会**重置授权**，需重新在系统设置中勾选。系统自带 `/usr/bin/python3` 已内置 pyobjc，调试阶段直接用它可避开这个问题。

## 11. 模块划分

```
say-pilot/
├── DESIGN.md
├── README.md
├── pyproject.toml
├── .mcp.json                  # 插件/客户端的 MCP 启动清单
├── .claude-plugin/            # Claude Code 插件与本地市场清单
├── skills/say-pilot/   # Agent Skill（SKILL.md + references）
├── scripts/probe_ax.py        # 独立探测脚本，无第三方依赖
├── scripts/install_skill.py   # 复制技能、可选注册 Claude/Codex MCP
├── src/say_pilot/
│   ├── types.py               # Rect / Target / TreeNode / 错误码 / 执行器协议
│   ├── permissions.py         # TCC 探测
│   ├── windows.py             # 窗口枚举、前台判定、边界校验
│   ├── screens.py             # 显示器枚举、per-display scale、屏幕间空隙判定
│   ├── policy.py              # 危险动作清单：静态基线 + 用户增量 + allow 白名单
│   ├── ax/
│   │   ├── provider.py        # AX 树采集与裁剪
│   │   ├── actions.py         # 语义动作
│   │   └── observer.py        # AXObserver 变更等待
│   ├── uia/                   # Windows 语义通道（与 ax/ 同级，只共享 TreeSnapshot）
│   │   ├── win.py             # PowerShell 桥接：snapshot / press / set_value / focus / increment / decrement / scroll / read
│   │   ├── tree.py            # 扁平 UIA 列表（带 depth）→ 压缩树，ControlType → Role
│   │   └── actions.py         # 语义动作（按 AutomationId 重新定位）
│   ├── vision/
│   │   ├── capture.py         # 截图与坐标换算
│   │   ├── coords.py          # CGEventPost 注入
│   │   ├── diff.py            # 动作前后降采样比对（TIFF IFD 取像素）
│   │   ├── cdp.py             # 浏览器通道
│   │   └── multimodal.py      # 多模态坐标登记
│   ├── instant.py             # 整句快命令语法（纯函数，不执行动作）
│   ├── voice/                 # 采集、端点检测、转写、提前转写会话、TTS、CLI
│   ├── agent/                 # OpenAI 兼容客户端、工具循环、文本 CLI
│   ├── resolver.py            # element_id → Target + 缓存
│   ├── dispatcher.py          # 通道选择、四道安全校验、降级、变化校验
│   └── mcp_server.py          # MCP 工具面
└── tests/                     # 纯逻辑测试，不依赖 pyobjc
```

## 12. 实施状态

| 模块 | 状态 |
|---|---|
| types / permissions / windows | 已实现，真机验证 |
| ax.provider / ax.actions | 已实现，真机验证（press / set_value / focus / increment / decrement 均生效；采集 5~544 节点，噪声已裁剪）。`increment`/`decrement` 实测于系统设置「声音」页的输出音量滑块：0.3125 → 0.4125 → 0.5125 → 0.4125，min/max 0.0~1.0；滑块已在最大值时 `increment` 返回 ok 但值不变（宿主侧无变化）。采集阶段对「结论与子树无关」的角色（`AXWebArea` / 滚动条族）直接停爬：Chrome 单窗口 4236ms → 47ms，输出逐字段一致 |
| vision.capture / coords | 已实现，真机验证（含 `right_click` / `double_click` / `triple_click` / `middle_click` / `scroll` / 多修饰键 / `fmt=png|jpeg|jpg|tiff` 四格式像素尺寸）；中键与三击用 `CGEventTap` 被动监听系统事件流验证（`clickState` 递到 3、`buttonNumber == 2`、无左键混入）；`drag` 已在 macOS 真机验证（文本编辑文档内拖拽选区，305ms，回读 `AXSelectedText` 从空变非空）；`activate` 两条路都验过：同应用两窗口时 z-order `[782,754]→[754,782]` 且前台未变，而对 `AXHelpTag`（`AXRaise`→-25206、`AXFocused`→-25205）如实报 `NOT_QUIET_CAPABLE`——本次修掉了「不检查 AX 返回码、把被拒写入报成 ok」（Windows 侧 `drag` 仍仅单测：沙箱 `SendInput` 全拒 `ERROR_ACCESS_DENIED(5)`，属环境限制；但走查中发现并修掉了两处 Windows 拖拽缺陷：中间帧像素直塞 `MOUSEEVENTF_ABSOLUTE` 的 0..65535 空间（轨迹全塌在屏幕左上角），以及 `ABSOLUTE` 单独使用时只映射主屏、与 `SetCursorPos` 的虚拟桌面坐标混用会把副屏起点搬到主屏边缘）；`fmt` 走白名单（`png/jpeg/jpg/tiff`），脏值在调 screencapture 前就拒绝 |
| resolver / dispatcher | 已实现，macOS 最近一轮 789 passed / 11 skipped（11 项跳过全是「需要 Windows 与 Windows PowerShell 5.1」的 UIA 集成用例）；Windows 侧此前 700 passed / 6 skipped（6 项跳过全因缺 pyobjc，是 macOS 专属用例）。覆盖降级、焦点等价、幽灵窗口、视觉坐标登记、CDP、CDP 节点动作推断、AXObserver、注入动作、TIFF 像素定位、安静模式、句柄 TTL、审计接线、拖拽端点校验、AX 元素指针动作投影、临时目录回收、死导入扫描、采集停爬等价性、元素身份键、UIA 层级还原与通道分流、UIA 降级来源标记、Windows 侧 CDP 优先级、权限 `ok` 的平台分支、树查询裁剪（AX / CDP / 视觉三通道）、采集预算与截断原因、工具注解、`set_value` 可写性探测、截图硬水位、`type_text` 键盘落点校验、动作三态不降级、截图几何 fail-closed、中键与三击的事件参数与越界拒绝、真机 WPF ScrollPattern 的「可滚才报 / 百分比变化 / 边界不降级」三态、CDP JS 异常上抛、CDP 滚动边界 `AT_EDGE`、降级链失败时保留原动作名、Windows `drag` 中间帧归一化、快命令、批量动作、语音端点与提前转写、OpenAI 兼容 HTTP 环回、技能/插件清单 |
| mcp_server | 已实现，10 个工具，工具层端到端验证（新增 `quick` / `act_sequence` / `voice_listen`） |
| 节点与按需视觉 | MCP 与独立 Agent 共用 `observe`。按剩余采集耗时、预计额外模型往返和输入量选择节点或图片。macOS 已验证区域裁剪、缩放和原图坐标登记 |
| CDP 通道 | 已实现，真机验证（example.com 37 节点；`c0` DOM 点击 → 页面真实跳转 iana.org）；`focus` 与 `click` 已分离，`c*` 句柄绑定 `target_id` 并 30s 过期；节点带 `actions`（按角色 + `focusable`/`disabled`/`readonly` 推断，见 §7.5，真机核对 press 真触发监听器、`type_text` 真改 value、禁用控件不报） |
| AXObserver 变更等待 | 已实现，真机验证（Chrome resize → `AXWindowResized`，注册 6 条，13ms 返回） |
| 注入后变化校验（`verify`） | 已实现，真机验证（打字 0.00477 / 放大 0.01302 / 静帧 0.0 / 点偏 0.0）；AX 语义动作同样生效 |
| 可配置危险清单（`policy`） | 已实现，真机验证（配置文件 `words` / `allow` 生效，`sender` 不误伤） |
| 多屏混合 DPI（`screens`） | 已实现；单屏真机验证，负 origin / 混合 scale 仅单测 |
| 审计日志（`audit`） | 已实现；写入/脱敏/轮转/只读容错单测，真机验证写入。覆盖 dispatcher 与 CDP 两条路径（attempt / done / blocked / error），含「句柄过期」这类到不了 dispatcher 的拦截 |
| 截图缓存清理（`prune_shots`） | 已实现；TTL、硬水位（按 mtime 删最旧）、单次批量上限、不碰外部文件均有单测，真机验证删除 3 个旧图 |
| 安静模式（`quiet`） | 已实现，真机验证（后台 click/type_text/key_press 全拒且前台未变；press 降级拒绝保留原动作名） |
| Windows 语义通道（`uia`） | 已实现，真机验证（计算器：`get_ui_tree` → `channel="uia"` 54 节点；`press` 命中 `InvokePattern` 驱动 `8+8=16`，全程不动前台）。与 AX 并列、只共享 `TreeSnapshot`：AX 是逐属性 IPC 递归，UIA 是一次性取子树再内存重整，裁剪策略不能共用 |
| UIA 语义滚动（`ScrollPattern`） | 已实现，真机验证（WPF 夹具 `ScrollViewer` 内 60 行文本，92 节点）：`down:1` 0% → 1.10%、`down:3` 1.10% → 10.68%、`up:1` 10.68% → 9.59%，`moved=true` 且滚动前后前台窗口 id 完全一致；再往上滚到 0% 报 `AT_EDGE`。`actions` 只在控件**自报** `VerticallyScrollable`/`HorizontallyScrollable` 时才给 `scroll`；`AT_EDGE` 是独立终态错误码，任何 `quiet` 取值下都不降级成滚轮注入；`VerticalScrollPercent` 读不到（自绘列表返回 -1）时标 `uncertain=true` 而不是冒充成功 |

## 13. 迭代顺序

1. ~~`scripts/probe_ax.py` 验证 AX 树读取与裁剪（单应用跑通）~~ ✅
2. ~~`resolver` + `ax.actions`：按 ID 完成 `press` / `set_value`~~ ✅（`focus` 同样验证）
3. ~~`vision.capture` + `coords`：准确截图并用固定坐标点验证换算~~ ✅
4. ~~`dispatcher`：验证四道安全校验与降级路径~~ ✅
5. ~~`mcp_server`：接入 agent~~ ✅
6. ~~视觉节点化：多模态模型看图 → `register_points` → `register_coord`~~ ✅（不内建 OCR）
7. ~~CDP 浏览器通道（`AXWebArea` 内部内容必须走 CDP）~~ ✅
8. ~~AXObserver 增量订阅（访达 544 节点 6.8s 属于 IPC 固有成本，只能靠增量解决）~~ ✅
9. ~~注入动作面补齐：`right_click` / `double_click` / `scroll`，并修掉 `key_press` 多修饰键丢失~~ ✅
   （真机证据：`cmd+shift+left` 整行选中、右键菜单弹出、`scrollY` 0→60→30→150）
10. ~~注入可观测性 + 安全策略可配置 + 多屏坐标~~ ✅
    - `vision.diff`：动作前后截图降采样比对，结论写 `ActionResult.change`；`unknown` ≠ 没变化
    - `policy.load_rules`：静态基线 + 用户增量 + allow 白名单；英文词边界、中文子串
    - `screens`：per-display scale、负 origin、屏幕间空隙必须报错
11. ~~健壮性补齐（数据丢失 / 无上限阻塞 / 静默失败）~~ ✅
    - 剪贴板快照改用 `NSPasteboard`，不再用 `pbpaste` 还原（后者会把图片剪贴板覆写成空文本）
    - `_image_size`：非 PNG 走 ImageIO 读像素尺寸，`fmt=jpeg/tiff` 不再报「不是有效 PNG」
    - `AXSecureTextField`：角色入白名单 + 值整类脱敏；未知新角色只要有动作就保留
    - AX 消息超时 2s（`app_element` 一次设置，向下继承），避免卡死应用占满线程池
    - 视觉降级直接返回 `[Image, 元数据]`，并附 `screen` 归属信息
    - 新增 `drag`（端点同样过窗口/屏幕校验）
    - 审计日志（attempt / done / blocked / error，敏感 value 脱敏，8MB 轮转）
    - 截图缓存 TTL 清理（只删自己的 `win*`）
12. ~~边界收紧：参数注入、通道误报、审计盲区~~ ✅
    - `fmt` 白名单（`png / jpeg / jpg / tiff`）：脏值会拼进输出文件名把图写到目录外，
      而 screencapture 对非法 `-t` 只返回 exit=1 且不落盘，调用方会被误导去查屏幕录制权限
    - AX 元素 + 鼠标类动作（`click` / `right_click` / `middle_click` / `double_click` /
      `triple_click` / `scroll` / `drag`）
      投影成坐标目标，不再报「动作 click 与通道 ax 不匹配」；不标记 `degraded`（本来就走注入通道）
    - CDP 动作接入审计（attempt / done / blocked / error），脱敏名单收敛到 `audit.SECRET_ACTIONS`
      一处（两条通道共用，分开定义迟早漏一条）
    - `act` 在到达 dispatcher **之前**的两种拒绝（句柄过期 / pid 与 window_id 都没给）也补审计
    - CDP 动作支持性校验前置到建连之前：`act('c0','drag')` 不再先去 `list_targets` 连浏览器，
      否则参数错误会被报成「端口上没有页面」
    - `Observer.add_app()` 改用 `provider.app_element()`：订阅阶段同样有 IPC，
      `wait_change` 的 timeout 约束不了它
    - 清理死导入（`dispatcher` 的 `INJECTION_ACTIONS`、`provider` 的 `Channel`、`mcp_server` 的 `json`）
    - 临时截图目录不再泄漏：`capture_window(out_dir=None)` 每次都 `mkdtemp` 一个
      `say-pilot-*`，而清理只 `unlink` 图片、从不 `rmdir` —— 真机 `$TMPDIR`
      实测堆了 69 个空目录（764K，只增不减）。新增 `capture.drop_shot()`：
      「父目录 = 系统临时目录 + 带我们前缀 + 已空」三条全满足才 `rmdir`，
      调用方指定的 `out_dir` 永不会被删；失败路径也一并收敛（不留空目录）
    - `diff_window` 的「基准图拍成了、第二张失败」分支也不再漏：旧写法直接
      `return unknown=True`，而基准图既没交给调用方也没删，PNG + 目录双漏
    - 死代码清理：`cdp._port_open`（先探测端口再连，实际一直是 `list_targets` 自己超时）
      与 `diff._dispose` 的双参数形态（只有一个参数在传）
13. ~~采集性能：结论与子树无关的角色空爬~~ ✅
    - 根因：`select()` 对 `AXWebArea` 只输出占位节点、对滚动条族直接 `return []`，
      但 `build_full` 已经把子树爬完了。Chrome 单窗口 5572 个元素 / 4236ms → 24 节点
    - 新增 `_STOP_SUBTREE_ROLES`（`AXWebArea` + `_SCROLL_ROLES`），在 `build_full`
      读完自身属性后直接返回，不读 `AXChildren`
    - 真机：Chrome 4236ms → 94ms（同窗口同输出 24 节点）；访达 1609 节点 / 31s 不受影响
      （那是真节点，不是空爬）
    - `tests/test_ax_stop_subtree.py`(9)：停爬集合边界、容器反向守卫（`AXScrollArea` 不能停）、
      停爬前后 `select()` 输出逐字段等价、同级顺序不变、占位节点仍带 `use CDP` 提示
14. ~~元素身份键：`id(el)` 不稳定，跨父去重是空的保护~~ ✅
    - 真机实测：同一底层元素两次 `AXChildren` 拿到两个不同包装，
      `id()` 相差数 GB，但 `==` / `hash()` 均相等（CFEqual / CFHash）
    - 修复：`_cf_key`（定义但零调用的死代码）换成 `_element_key`，
      **直接返回元素本身**做 dict 键 —— dict 先 hash 定位再用 `==` 确认，
      碰撞时不会把两个不同元素误合并（比只取 `hash()` 安全）
    - 影响面已精确界定：`_children_idx`（跨父去重）真的失效；
      `_attrs`（属性缓存）仍有效，因为一次 `AXChildren` 的列表在递归里保持同一引用。
      **但地址复用会造成错误命中**：包装对象回收后，新对象 `id()` 可能落在同一地址，
      于是把元素甲的 `AXTitle`/`AXValue` 当成元素乙的返回 —— 这是数据正确性问题，
      不只是性能问题（上文的回归验证：退回 `id()` 后 4 项单测失败）
    - 真机对照（访达 5777，最易出现复用）：
      元素键 展开 1805 / 跳过 0 / 输出 1609 / 43.5s
      `id` 键 展开 1805 / 跳过 0 / 输出 1609 / 44.8s
      → 本机该窗口**无跨父复用**，所以节点数与输出完全一致；
      修复的价值是让保护在遇到复用（大表格/多列图标）时真的生效
    - 其它窗口节点数逐个比对均未变：Chrome 24 / Ghostty 4 / 备忘录 100 /
      活动监视器 26 / Antigravity 1 / 贝锐向日葵 1
    - `tests/test_ax_element_key.py`(8)：跨包装去重、不同元素不误合并、
      不可 hash 退化键、复用图标只展开一次、属性缓存跨包装命中且不串元素
15. ~~注入面补 `middle_click` / `triple_click`~~ ✅
    - `click` 的 `double: bool` 换成 `count: int`（1~3，越界报 `ACTION_UNSUPPORTED`）；
      三击并非新增事件序列，只是把 `kCGMouseEventClickState` 递到 3
    - `_MAC_BUTTONS` / `_WIN_BUTTONS` 两张按钮表：mac 中键走
      `kCGEventOtherMouseDown/Up` + `kCGMouseButtonCenter`，Windows 接上原本零调用的
      `_MOUSEEVENTF_MIDDLEDOWN/_MOUSEUP`
    - 按钮名改白名单 + 报错：原写法 `left if button == "left" else right` 会把任何拼错的
      按钮名静默降为右键，而右键菜单是有副作用的界面变化
    - CDP 侧**刻意不支持**两个新动作：DOM 派发 `auxclick` 与浏览器原生中键（新标签页）
      语义不同，报一个「看起来支持」的动作名会让调用方误以为链接已被中键打开
    - 真机验证方式：`CGEventTap` 被动监听系统事件流（不看返回值）。三击实测
      `Down/Up × 3，clickState = 1,2,3`；中键实测 `OtherMouseDown(25)/OtherMouseUp(26)`
      且 `buttonNumber == 2`，无左键混入

16. ~~UIA `ScrollPattern`：让 Windows 滚动也进「不打扰」行列~~ ✅
    - 判据是「控件自报可滚」（`VerticallyScrollable` / `HorizontallyScrollable`）而不是
      「有 ScrollPattern」：静态容器也暴露 Pattern，只判存在会让树里挂满不可用的 `scroll`
    - 滚完回读 `VerticalScrollPercent` / `HorizontalScrollPercent`：`Scroll()` 到边界不抛异常、
      只是不动作，不回读就会把「没动」报成成功
    - 新增终态错误码 `AT_EDGE`，任何 `quiet` 取值下都不降级成滚轮注入——降级只会再撞一次边界
    - `scroll` 单独放在 `UIA_SEMANTIC_ACTIONS`，不进共用 `SEMANTIC_ACTIONS`：AX 侧没有语义等价物，
      并进去会让 macOS 滚动先走一条必然失败的路径且无坐标原语可降级
    - 真机证据（WPF 夹具 `ScrollViewer` + 60 行文本，92 节点）：`down:1` 0% → 1.10%、
      `down:3` 1.10% → 10.68%、`up:1` 10.68% → 9.59%，`moved=true`；
      滚动前后前台窗口 id 一致；再往上滚报 `AT_EDGE`
    - `tests/test_uia.py`(13)：通道归属、参数复用、detail 带百分比、无百分比标 uncertain、
      边界是终态、不可滚时指向另一个目标、方向透传、不需前台、边界不降级、安静模式失败点明两条路
    - `tests/test_coords_actions.py`：三击 `clickState` 曲线、中键事件类型与按钮号、
      未知按钮名零事件、`count` 取 `0/-1/4` 均拒绝

## 14. 未决问题

- ~~视觉节点化选型：优先 Vision framework `VNRecognizeTextRequest`（系统自带，无外部依赖）~~
  → 已定为：不内建识别，截图以 MCP `Image` 返回，由宿主 agent 的多模态模型给坐标
- MCP 与独立 Agent 仅在同一会话、窗口和采集预算下复用最近一棵 AX 树，最长 2 秒。
  采集前订阅 AXObserver，下一次读取时检查通知。收到变化、执行动作或主动刷新时整棵失效。
  订阅失败、空树、幽灵窗口、UIA 和 CDP 均不复用。动作前再核对 AX 目标的原生角色、标题、可用状态和位置。
  `wait_change` 仍可用于异步更新，日常查询无需启动持续轮询或连续截图。
- ~~是否需要对"点击后界面变化"做一致性校验（操作前后截图 diff），防止无声点偏~~
  → 已定为：做，但**默认关闭、按需 `verify=true`**，且「没变化」只标注不抛错。
  抛错会诱发重复点击危险按钮。实现上用 `sips` 降采样 + 亮度通道比对，不引入图像库；
  **必须解析 TIFF IFD，不能取文件尾部**（尾部是 sips 附带的 ICC profile，取它会恒定判为无变化）。
  已知上限：48×48 抓不住逐行文字级小改动，也识别不了「变化发生在其他窗口」
- ~~危险动作清单由谁定义：静态语义表，还是首次运行学习~~
  → 已定为：**静态基线 + 配置增量，不做学习**。学习产生的行为漂移无法向用户解释，
  且「昨天能点、今天点不了」在自动化里是最难排查的故障类型。基线不可关闭，只可叠加/白名单
- 多屏混合 DPI（Retina + 普通屏）下的跨窗口操作如何统一坐标
  → 已定为：截图走**窗口级**（`screencapture -l`），scale 由像素宽反推，跨屏也天然正确；
  窗口归属按相交面积算并写进输出；混合 DPI 跨屏时向上报告误差而不假装精确。
  **仍未在硬件上验证**：开发机只有一块 2x 屏，混屏路径全靠构造的假显示器列表覆盖

## 15. 刻意不做的取舍

与 ocu 对照时列出的能力差距里，有五项经证据核对后判定为**不该做**，
不是漏做——写在这里是为了让下一个人知道这些是权衡结果，不要当缺陷去补。
（同期列出的中键与三击已落地，见 §13 第 15 项。）

**1. 采集侧定向查找（`query` 只裁输出、不剪采集）**

现象：`query` 与三个预算参数全在**输出侧**生效，采集仍爬全树。ocu 是 bounded 遍历，
命中即停。

为什么不做：采集侧剪枝会**静默漏掉命中项**。`select()` 会把表格的 Cell/Row 文本从子节点
折叠进父节点的 label，剪枝层看不到这个折叠关系，剪掉的分支里可能就有所要的文本。
一个会漏结果的查询比一个慢但完整的查询更难用——调用方无法从输出看出「没找到」与
「没去找」的区别。

替代手段：真正的耗时不在输出裁剪，而在空爬。停爬「结论与子树无关」的角色后，Chrome 单窗口
4236ms → 94ms，活动监视器 43s → 百毫秒级（§13.13），而且输出逐字段等价。要更快就窄化
`window_id`，不要把正确性换速度。

**2. `select_text`（按文本定位并放置光标）**

为什么不做：`focus` + `set_value` 已覆盖「把某段文本送进某个控件」的绝大多数需求。
按文本定位要求选区跨节点、要求反向映射回元素 ID，是编辑器专用能力；收益对不上长期维护成本，
且选区语义在 AX / UIA / CDP 三条通道上各不相同，很难给出一致的契约。

替代手段：需要局部替换时，读节点 `value` → 自行拼好新值 → `set_value`（写完有回读校验，
不一致报 `VALUE_NOT_APPLIED`）。

**3. 应用启动（`NSWorkspace.openApplication` / `launchIfPossible`）**

为什么不做：与 `quiet` 理念直接冲突。启动必然抢前台，而本项目的核心承诺是「默认不动用户
当前在用的东西」。一个 `quiet` 默认开启的工具里内置「把别的应用切到前台」的入口，
迟早会被误用成「无提示地抢焦点」。

替代手段：只枚举**已运行**的应用与窗口（`list_windows`）。启动应用属于宿主 agent 的职责，
不是执行器的。

**4. 轮次结束协议（`notifications/turn-ended`）**

为什么不做：`notifications/turn-ended` **不是 MCP 标准方法**，宿主永不发它，实现了也是
死路径。而且 `mcp 2.3.0` 的 `MCPServer` 根本没有注册通知回调的入口
（`add_notification_handler` 只存在于 lowlevel `Server` 上）。

另一条被反复提起的担心也不成立：**未知通知不会报错、不会断连接**。
`mcp` 的 runner 对未注册通知是 `logger.debug(...)` + `return`（`runner.py:271-277`）。

替代手段：资源释放已有 30s 句柄 TTL 兜底；`prune_shots` 处理截图缓存。不需要额外协议。

**5. 统一配置文件（`~/.config/say-pilot/config.json`）**

为什么不做：已有三套 env 机制（`SAY_PILOT_HOME` / `SAY_PILOT_RISKY_FILE` /
`SAY_PILOT_AUDIT_*`）够用。更重要的是，现有常量（48×48 校验粒度、停爬角色集、
注入相位序列）全部是真机实测收敛出来的；过早把它们变成可配项，只会抬高「点偏」的归因成本——
出事时先要排除「是不是有人改过配置」。

替代手段：要改行为就改代码并在测试里留下依据。真正需要用户自定义的只有危险词清单，
那已经有 `policy` 文件了。

后续补充了范围更窄的 `say-pilot.conf`：它只管理跨客户端共用的 STT/TTS
设置，避免把语音服务地址与密钥绑在 Codex 的配置里；采集、安全和执行常量仍不做
统一配置。它不是这里否决的「所有行为都能改」的配置文件。

### 曾经的第六项：UIA `ScrollPattern`（已补齐）

原记录是「不做」：Windows 上的滚动只能靠鼠标注入，而注入要求前台，补上 `ScrollPattern`
能让 Windows 滚动也进「不打扰」行列；但当时开发机是 macOS，写出来只能给单测，
不做半成品。现在有 Windows + WPF 环境，按同一套标准（真机跑出数字才写进状态表）实现了。
四条设计选择各自对应一种具体故障：

1. **判「可滚」而不是判「有 Pattern」**。静态容器同样暴露 `ScrollPattern`，只是自报
   `VerticallyScrollable=false`。只判 Pattern 存在会让树里几乎所有容器挂上 `scroll`，
   模型照着发必然拿到 `NOT_SCROLLABLE`，而错误信息里没有任何线索指向「这个容器本来不滚」。
2. **滚完回读百分比**。`Scroll()` 到边界**不抛异常、只是不动作**，不回读就会把「一动不动」
   报成成功，调用方继续往下走并在下一步莫名失败。回读不变即 `AT_EDGE`。
3. **`AT_EDGE` 独立成码**。它和 `ACTION_UNSUPPORTED` 的处置完全相反：后者该换目标或换通道，
   前者只能接受。混在一起，调用方要么白白换目标，要么降级成滚轮注入把边界再撞一次。
4. **读不到百分比时标 `uncertain`**。自绘列表的 `VerticalScrollPercent` 恒为 -1。
   此时声称成功是数据造假（可能根本没动），报失败又诱发重复滚动，只能如实说「做了但验不了」。

另一个刻意的克制：`scroll` **不进**共用的 `SEMANTIC_ACTIONS`，而是单独的
`UIA_SEMANTIC_ACTIONS`。AX 侧没有滚屏语义等价物，把它并进去会让 macOS 的 `scroll`
先走一条必然失败的语义路径，失败后又没有坐标等价原语可以降级——把本来能工作的滚动变成报错。

## 16. 语音、快命令与模型编排（2026-12 重构）

这一轮解决的是延迟与接入面：固定命令不再等模型，多步动作不再逐步等宿主往返，语音在停顿时就开始转写；模型层只认 OpenAI 兼容协议，并把同一套工具打包成 Agent Skill 与 Claude Code 插件。

### 16.1 快命令

`instant.py` 只是纯解析器，输入文本、平台和是否浏览器，输出 `Intent(kind, action, value, label, note)` 或 `None`。规则采用**整句锚定**，不做句内模糊搜索：「向下滚动三行」命中，「帮我打开设置然后向下滚动」不会被误拆成滚动并执行一半。

支持滚动、按键和弦、文本输入、指针处点击、通用快捷键、仅浏览器可用的查找/刷新/标签页快捷键，以及 15 秒内的滚动续作。`click` 取 `coords.pointer_position()` 形成 2×2 逻辑矩形，最终仍投影成坐标目标；指针不在目标窗口内时由原有边界检查拒绝。

`SayPilot.quick` 只有命中才构造 `Target` 并交给 `Dispatcher.dispatch`，所以危险词、`quiet` 前台约束、坐标边界、Windows 键盘落点与审计一个不少。未命中直接返回 `matched=false`，不移动鼠标也不发键盘事件。重复滚动只在前一次滚动成功后写入 `_last_quick_scroll`，15 秒过期；`again` 原样重复步长，`a little more` 取一半且至少 1 格。

这是有意的能力边界：语法只覆盖高频、低歧义的短动作。复杂目标仍交给模型与语义树，不把一句自然语言偷偷解释成一串动作。

### 16.2 批量动作

`act_sequence` 在一次 MCP 调用里执行最多 50 步。每步可传 `text` 调 `quick`，或传 `element_id` 和 `action` 调 `act`。对 `press`、`focus`、`set_value`，还可以用 `window_id`、`role` 和完整 `label` 现场匹配唯一可执行控件，再走原有的 `act` 校验。默认 `stop_on_error=true`，失败即停，返回 `executed / total / stopped_early`。已完成的步骤不会回滚或重试。

调用方可传 `observe_window_id` 与 `observe_query`，动作后附带一次新的 `get_ui_tree`，省掉「执行—再看界面」的额外往返。批量只适合同一观察结果下已经确定的连续动作；中间点击会改界面时，后续 `e*` 句柄可能已过期，正确做法是拆段并依靠 `snapshot` 重新规划，而不是靠重试掩盖失效编号。

### 16.3 语音链路

`EndpointDetector` 每 20 毫秒处理一帧，待机时用指数移动平均学习底噪。阈值取 `max(-46 dBFS, noise_floor + 12 dB)`，保留开口前 240 毫秒的录音。有效语音停顿 300 毫秒后发出带当前 PCM 的 `pause`。普通录音丢弃不足 200 毫秒的短促声。持续 1200 毫秒且整窗音量极差不超过 2 dB 时按稳态噪声结束录音，避免一直等不到静音。

单次监听以 800 毫秒静音断句，默认录音预算 15 秒，包含等待开口的时间。`VoiceSession` 在停顿处提前转写，同一时间最多运行一个提前请求。停顿后没有续说且缓存对应本句时复用结果。续说或提前转写失败时，用完整音频重新转写。

连续监听以 1100 毫秒静音断句，默认从开口起单句最长 30 秒。每句结束后转写一次，避免多次停顿产生的请求占用串行识别器。全双工监听在原生消息读取线程持续采集，普通录音用独立线程复用同一输入流。两条路径在转写和投递期间都继续采集，最多暂存 8 句。队列溢出时停止采集并报告错误，未处理的积压语音会丢弃。普通录音只在实际播放和尾音期间避开外放，等待合成时仍能收音。

普通语句默认需累计 200 毫秒有效声音，其中至少 40 毫秒有基音。单频提示音按静音处理，孤立尖峰不会重置断句计时。临近句尾出现新起音时最多多等 80 毫秒，给清辅音之后的元音留出时间。连续 1.2 秒音量极差小于 1 dB 的稳定背景声会从句尾剔除。识别和投递时过滤特殊标记、噪声标签及只含语气词的结果。

API 转写走 `/audio/transcriptions` multipart，只依赖标准库。默认端点是本机 whisper.cpp `http://127.0.0.1:8178/v1`；`say-pilot.conf` 可改到任意兼容服务。macOS/Linux 的默认位置是 `~/.config/say-pilot/say-pilot.conf`（Linux 遵循 `XDG_CONFIG_HOME`），Windows 位于 `%APPDATA%\say-pilot\say-pilot.conf`，`SAY_PILOT_CONFIG` 可覆盖路径。文件用 TOML 顶层键值语法，只接受 `SAY_PILOT_STT_*`、`SAY_PILOT_TTS_PROVIDER`、`SAY_PILOT_TTS_VOICE`、`SAY_PILOT_TTS_API_VOICE`、`SAY_PILOT_TTS_BASE_URL`、`SAY_PILOT_TTS_API_KEY`、`SAY_PILOT_TTS_MODEL`、`SAY_PILOT_VOICE_FULL_DUPLEX` 与 `SAY_PILOT_VOICE_REPLY_HINT`；解析失败时报告路径和位置，不回显可能包含密钥的内容。优先级为显式参数 → 同名环境变量 → 配置文件 → 默认值。`SttConfig.public_dict()` 只暴露是否设置了 key，`describe_config()` 只返回路径和存在状态。普通录音用可选依赖 `sounddevice`，固定转成 16kHz 单声道 PCM16；`read_wav` 允许离线输入 WAV 并重采样，便于无麦克风环境排查。TTS 的 `SAY_PILOT_TTS_PROVIDER` 支持 `system`（默认：macOS `say`、Windows `System.Speech`）、`api`（OpenAI 兼容 `POST {SAY_PILOT_TTS_BASE_URL}/audio/speech`，返回的 WAV 在 macOS 全双工可用时由原生监听器播放，其他情况下由 `afplay` / `SoundPlayer` 播放，只把待朗读文本发给 TTS 接口，不调用 LLM）与 `auto`（本机优先，限播放前失败时回退 API）。系统音色 `SAY_PILOT_TTS_VOICE` 留空时用系统默认音色，Windows 音色名经环境变量传给 PowerShell，避免命令行转义注入；API 音色由 `SAY_PILOT_TTS_API_VOICE` 指定（默认 `alloy`，`provider=api` 且未设时沿用 `SAY_PILOT_TTS_VOICE`），密钥只以 Bearer 头发送，`public_dict()` 只暴露 `api_key_set`。

`voice_listen` 只做录音、转写和 `quick`。命中就按快命令执行；未命中设置 `needs_model=true` 返回文本，让当前宿主 agent 用自己的模型规划。`execute=false` 仅转写，不触碰桌面。`MicError` 映射为 `PLATFORM_UNSUPPORTED`，`SttError` 映射为 `INTERNAL`，两者保留可执行的 `hint`。`say-pilot-voice` 是同一链路的 CLI，并可用 `--agent` 接上下一节的模型循环。

### 16.4 OpenAI 兼容模型循环

宿主 agent 中运行时，规划与推理使用宿主自己的模型：`voice_listen` 未命中快命令时返回 `transcript` 与 `needs_model`，不加载本项目的 LLM 客户端。`OpenAICompatibleClient` 只服务于可选的终端 `say-pilot-agent` / `voice listen --agent` 路径，发送 `POST {base_url}/chat/completions`。请求体仅含 `model`、`messages`、可选 `tools` / `tool_choice=auto` 与 `temperature`，不附加某家专属字段；有 key 时加 Bearer 头，本地地址允许无 key。`LLMConfig.from_env` 读取 `SAY_PILOT_LLM_*`，API key 可从 `OPENAI_API_KEY` 回退；它不读取 `say-pilot.conf`，插件配置也拒绝 `SAY_PILOT_LLM_*` 键。这里用的是 API Key，不涉及 ChatGPT 账号登录或 OAuth 会话；401/403 的提示也直接指向 API Key。

`Agent.run(text)` 先尝试一次 `quick`。命中或安全层拒绝都立即结束，不再请求模型；只有未命中（或没有前台窗口导致 `WINDOW_NOT_FOUND`）才进入模型循环。循环给模型六个工具：`list_windows`、`get_ui_tree`、`act`、`quick`、`act_sequence`、`wait_change`。工具名、参数都过白名单；`allow_risky` 不在白名单且永远不会传给执行层，模型传了返回 `ARGUMENT_NOT_ALLOWED`。这是“模型可决定做什么、不能替用户放行危险动作”的边界。

默认最多 12 轮，单条工具结果超过 12000 字符就截断并提示用 `query` / `max_nodes` 收窄。工具返回的 `SayPilotError` 变成结构化结果供模型改路，`LLMError` 则终止并给出服务地址、API Key、模型名或 `/v1` 后缀的可执行提示。`say-pilot-agent --text` 和 `voice listen --agent` 都只是这个循环的入口，不另写一套工具逻辑。

独立 Agent 默认启用图片工具，增加 `register_points` 和图片参数；设置 `SAY_PILOT_LLM_VISION=0` 可关闭。同一批工具全部回填后，按 `image_url` 发送一次图片。下一轮起只保留文字。选择图片时，坐标登记可能增加一轮请求。选择节点时，若精简正文已经超过工具返回上限，也为重新查询预留一轮。`model_calls` 统计请求次数，`model_ms` 记录完整请求耗时。

### 16.5 技能与插件打包

技能遵循 Agent Skills 的目录约定：`skills/say-pilot/SKILL.md` 带 `name`、`description`、`license`、`compatibility` 与版本元数据，`references/` 放工具速查和环境配置。正文把调用顺序、快命令句式、何时转向视觉、语音返回语义、`needs_model` 交接、安全红线和错误恢复写清；宿主里工具带前缀也能按可见名称找到。

技能通过 MCP 驱动桌面操作，规划交给宿主 agent 自己的模型。无 MCP 的宿主应先注册 MCP；`say-pilot-agent --text` 只保留为独立的终端入口，不作为技能绕过宿主模型的回退路径。这样模型凭据与对话上下文都留在宿主里，插件只负责语音、桌面工具和安全执行。

Claude Code 插件采用标准根布局：`.claude-plugin/plugin.json` 描述插件，`.claude-plugin/marketplace.json` 指向仓库根，`.mcp.json` 以服务名 `say-pilot` 启动 `say-pilot`，根 `skills/` 自动作为插件技能。`scripts/install_skill.py` 负责另外两种常见用法：复制到 `~/.claude/skills`、`~/.codex/skills`、`~/.agents/skills` 等目录；或调用本机存在的 `claude` / `codex` CLI 注册用户级 MCP。脚本只声明动作，`--dry-run` 不写文件也不改配置。

插件与技能不捆绑 Python 运行时，也不携带密钥。使用前仍需把本包装进目标 Python 环境，让 `say-pilot*` 命令进入宿主可见的 `PATH`；模型由宿主 agent 自己管理，STT/TTS 设置放在用户级 `say-pilot.conf` 或同名环境变量中。

### 16.6 验证边界

本轮新增测试覆盖：整句语法与未命中无副作用、批量停止与快照、端点状态机与噪声逃逸、提前转写复用/重试、`voice_listen` 的错误映射、模型循环的短路/白名单/轮数/截断、插件配置路径与优先级、错误脱敏、TTS 音色接线、配置与错误提示、技能安装与清单结构。`test_http_end_to_end.py` 起真实 `ThreadingHTTPServer` 环回服务，不 monkeypatch `urlopen`，验证了转写 multipart WAV、模型 JSON + Bearer 鉴权、工具调用响应和真实 HTTP 401 的映射。

当前验证仍止于本机 macOS 与模拟依赖：已安装 `sounddevice 0.5.6` 并识别到内建麦克风，但没有用真实麦克风完成录音验收；Windows 的采集、TTS 与该轮回归未在 Windows 真机执行；没有向任何真实第三方模型或转写服务发请求；没有安装 `claude` CLI，未运行官方插件校验；也没有覆盖真实 GUI 的语音操作或可报告的延迟基准。单测证明协议与路由成立，不替代这些目标机验收。

### 16.7 与 freefall、opensky 的关系

[freefall](https://github.com/walidboulanouar/freefall) 提供了固定句式不进模型、说话中提前转写、模型与执行层解耦的思路；[opensky](https://github.com/saadkamal/opensky) 提供了 20ms 音频块、停顿时提前转写、未命中再交给模型、15 秒滚动续作与本地 whisper.cpp 端点等做法。两者都是 MIT 项目，此处按其公开设计在 Python 和现有安全层上重写，没有复制其桌面壳或应用代码。

没有迁移的部分包括常驻屏幕流、Electron/Swift 界面、图形审批、workflow 录制和随包分发的语音模型。它们依赖长期运行的应用壳与另一套权限模型；当前项目的定位是可被任意 agent 安装的 MCP Server + CLI + 技能，重点是把每条动作路径的等待时间降下来，同时保留原有的安全检查。macOS 的实时全双工语音基础链路已单独实现，见下一节。

### 16.8 全双工语音与实时打断（macOS）

原生辅助程序 `voice/macos_audio_helper.m` 用同一个 `AVAudioEngine` 采集麦克风和播放 TTS。输入节点开启 `VoiceProcessingIO` 做回声消除与降噪，关闭自动增益，系统输入和输出音量保持不变。`AVAudioSinkNode` 只复制到预分配的 16 个槽位并合并通知，每个槽位最多容纳 4096 帧。串行采集队列负责转换为 16 kHz 单声道 PCM16，每 20 毫秒发送一帧。设备配置变化、输入格式异常、缓冲区溢出和约 3 秒无数据都会触发普通录音回退。静音帧也属于有效数据。

系统 TTS 用 `say -o` 合成 AIFF，API TTS 返回 WAV。播放器通过本机会话套接字接收文件路径，在最后一块音频收到 `AVAudioPlayerNodeCompletionDataPlayedBack` 时报告完成。停止时递增播放代号，丢弃迟到的回调。`auto` 优先本机，仅在确认尚未播放且合成或启动失败时尝试 API。直放进程已经运行、播放超时、全双工请求已提交或用户已打断时都不重播。`voice_speak` 的 `tts.provider` 保留配置值，`engine` 和 `actual_provider` 记录实际引擎，`voice`、`playback`、`elapsed_ms` 记录音色、播放路径和耗时，发生回退时还会返回 `fallback_reason`。

各次朗读独立记录回声窗口，合成期间可以取消，但不抑制输入。全双工监听避开其他会话的播放与所有直放音频，已确认的插话在此期间按静音推进断句。面板逐行打断只影响该会话。

播放开始时保留正在说的句子和不足一帧的音频，重新确认播放期间的人声。只在空闲时采集环境音量，用最近 2 秒空闲帧的第 20 百分位加 9 dB 作为门槛，限制在 −42 到 −24 dBFS 之间。播放期间冻结门槛，避免把正在说话的音量当成底噪。

默认使用 WebRTC VAD 模式 1。最近 9 帧中至少 8 帧有效，共 160 毫秒。有效帧须超过音量门槛并排除单频音。其中至少 6 帧通过 VAD，轻声延续时允许至多 2 帧以基音证据补足。至少 3 帧需有约 80～400 Hz 的周期性，去掉最高和最低各一帧后音量极差至少 1 dB。加载不到 VAD 时仍检查音量、周期性和起伏。候选音频先留在短缓冲区，确认后连同起音交给端点检测器，允许本句短于普通录音的 200 毫秒门槛。播放前已在发音的句子可以连续收尾，打断仍要求播放开始后的新证据。其余未确认的播放帧只按静音推进上一句的结束计时。

正常播完或手动停止后继续过滤 400 毫秒的尾音。如果此时已检测到候选人声，最多再等一个确认窗口，避免截掉短指令的开头。保护期内确认的人声会进入转写，空闲时不会触发新的取消。

每次插话递增会话代号并暂停新动作。正在执行的批次、单次动作、等待操作和内置 Agent 在检查点比对代号，旧代号即使在解除暂停后仍然失效。无播报时通过同会话的任务锁识别正在进行的操作，空闲连说不会互相取消。已按下的修饰键、鼠标按键和滚动手势会收尾。自动模式按录制顺序转写并经 `codex queue` 投递，后续插话不会丢弃已录完的前一句。唤醒失败时在 `last_result` 中保留 `queued=true` 和 `woke=false`。手动模式由 `voice_next` 消费。只有匹配的代号可以解锁。悬浮窗暂停时立即通知采集端退出，并在转写前后和动作检查点核对停止信号。空转写、识别或投递失败、停止监听会清理本轮暂停，异常退出时有 30 秒超时保护。

已经发给系统的事件无法撤回。内置 Agent 在等待模型响应时约每 30 毫秒检查一次取消状态，插话后取消本地 HTTP 请求并丢弃过期结果。断开连接不保证服务端停止计算或计费。MCP 无法强停外部宿主的模型推理，也无法判断宿主恢复后新发起的独立工具调用是否沿用了旧计划。宿主收到 `VOICE_INTERRUPTED` 或 `barge_in=true` 后应停止原计划，按新输入重新规划。离线测试使用模拟播放器、音频帧和进程协议，外放回声抑制、多人同时说话、设备切换及实际停声延迟仍需实机验收。
