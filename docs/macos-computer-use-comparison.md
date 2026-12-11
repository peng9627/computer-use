# macOS computer-use 横向对照与增强分析

对照对象：`iFurySt/open-computer-use`（简称 ocu，Swift + 私有 SPI）、
`e2b-dev/open-computer-use`（简称 e2b，Python + 纯视觉 grounding）、
本仓库。全部结论基于源码走查 + 本机实测（Apple Silicon，macOS 14.8.9，
pyobjc 13.1），实测脚本不改变任何窗口状态。

结论先行：**本仓库在「后台窗口操作」这条轴上是三者中最优的，真正落后的是
「单次调用的固定成本」——截图与属性读取。** ocu 的优势几乎全部来自
私有 SPI 与更激进的观测预算，能借鉴的是它的**结构**（定向查找、独立开关、
时序常量化），不能借鉴的是它的**实现手段**（私有 SkyLight 符号）。

## 1. 三者的分层差异

| 维度 | ocu（Swift） | e2b（Python） | 本仓库 |
|---|---|---|---|
| 元素寻址 | AX 树 + `TargetedElementRegistry`，`indexBase=1_000_000`、TTL 120s | 无元素概念，纯屏幕坐标 | AX 树 + `e*`/`v*`/`c*` 句柄，TTL 30s |
| 主路径 | AX 全树快照（1200 节点 / 64 层预算） | 截图 → VLM 描述 → VLM 决策（每步固定 3 次 LLM 调用） | AX 全树 + 内存裁剪（3000 节点 / 40 层） |
| 定向查找 | 有 `query`：免截图、免全树，返回 `liteSnapshot` 后按索引执行动作 | 无 | 有 `query`，但只在**输出侧**裁剪：树仍全量采集（见 5 节） |
| 网页内容 | `webAreaRewalkAttempts=30 × 0.1s` 等 Chromium 懒加载 | 截图看像素 | `AXWebArea` 停爬，占位 + 转 CDP 通道 |
| 后台键盘 | 需私有 SPI `SLPSPostEventRecordTo`（`sky_key`），默认失败 | 直接 `xdotool` 式注入到当前焦点 | `CGEvent.postToPid`，真机验证不切前台 |
| 后台点击 | 需私有 SPI `sky_click`；`auto` 回退会 activate 抢焦点 | 坐标点击，必须前台 | AXPress / UIA Invoke，真机验证不动前台 |
| 截图 | 私有 `SLSHWCaptureWindowList`，回退 SCK | ffmpeg `x11grab` 录屏 | `screencapture -l`（现已改为 CG 直取优先） |
| 写后回读 | `actionReadBack` 默认 true，可环境变量关闭 | 无 | `verify=true` 可选，前后帧比对降采样 |
| 密码字段 | bundle denylist（1Password / Bitwarden / …）+ 依赖应用自报 | 无处理 | `AXSecureTextField` 值整类脱敏 + 审计日志脱敏 |
| 轨迹回放 | `OPEN_COMPUTER_USE_DEBUG_TIMING` 输出时序 | 每步落盘 HTML 彩色日志 + 录屏 | 审计 JSONL（attempt / done / blocked / error，8MB 轮转） |
| 时序可调 | 全部常量化 + 环境变量（`TYPE_CHUNK_DELAY` 等） | 两个常量（`TYPING_DELAY_MS=12`） | 常量化（`coords.py` 七个命名常量），但不可运行时改 |

一句话：ocu 把「观测成本」当成一等公民来工程化，e2b 停留在 2024 年的
截图 + 三次调用范式，本仓库的强项在**动作侧的正确性与安全边界**。

## 2. 本机实测

### 2.1 截图：子进程是主要成本

同一台机器、同一个 1680x1025 的 Retina 窗口，5–9 次取中位：

| 路径 | 抓图 | 出文件（PNG 2x） | 说明 |
|---|---|---|---|
| `screencapture -l`（原路径） | — | **265 ms** | 进程启动 + 编码 + 落盘，全套 |
| `CGWindowListCreateImage` + `CGImageDestination` | **0.8 ms** | **147 ms** | 编码占 99%，抓图本身近乎免费 |
| 同上，`kCGWindowImageNominalResolution`（1x） | 0.8 ms | 49 ms | 快 3 倍，Retina 细节丢一半 |
| 同上，JPEG q=0.85 | 0.8 ms | 100 ms | 体积约为 PNG 的 85% |
| 私有 `SLSHWCaptureWindowList`（仅抓图） | **6.2 ms** | 需自编码 | 私有符号，本机 dlsym 直接 not found |
| ScreenCaptureKit | 未测 | 未测 | 本机未装 `pyobjc-framework-ScreenCaptureKit` |

`capture_window()` 端到端（含 `get_window`、`prune_shots`、尺寸解析）：

| 窗口 | CG 快路径 | CLI 回退 | 比值 |
|---|---|---|---|
| Antigravity 1680x1025 | 173 ms | 261 ms | 1.5x |
| Google Chrome 1680x966 | 141 ms | 250 ms | 1.8x |
| 计算器 232x321 | **21 ms** | 157 ms | **7.5x** |

结论：收益不是「固定省 250ms」，而是**与窗口面积强相关**——小窗口几乎瞬间，
大窗口受限于 PNG 编码。真正的下一档收益在编码（1x 或 JPEG），不在抓图。

两条路径的像素**逐像素相同**（缩略图 128px 比对，四个窗口差异点均为 0/11904，
0.00%），且 `scale = 像素宽 / 逻辑宽` 在两条路径下都得到 2.000。
被完全遮挡的窗口（计算器、Ghostty、活动监视器）两条路径同样能出图且内容一致
——这是安静模式能继续使用快路径的前提。

### 2.2 AX 属性读：批量读带来 3.1x

`AXUIElementCopyMultipleAttributeValues` 一次拿 10 个属性：

| 方式 | 每元素耗时 | 样本 |
|---|---|---|
| 逐属性 `AXUIElementCopyAttributeValue` ×10 | 0.83 ms | 200 元素 |
| 批量 `AXUIElementCopyMultipleAttributeValues` | **0.24 ms** | 同批 |

`snapshot()` 端到端（7 次中位）：

| 窗口 | 改动前 | 改动后 |
|---|---|---|
| Antigravity | 22.0 ms / 3 节点 | 16.4 ms / 6 节点 |
| Google Chrome | 45.5 ms / 19 节点 | 32.1 ms / 22 节点 |
| 计算器 | 32.1 ms / 22 节点 | 32.5 ms / 25 节点 |
| Ghostty | 80.4 ms / 4 节点 | 76.9 ms / 7 节点 |
| 活动监视器 | 37.9 ms / 26 节点 | 34.9 ms / 29 节点 |

批量读有两个必须归一的坑，都是「静默失败」型：

- **属性不存在时返回的不是 `None`**，而是一个包着 `AXError` 的 `AXValue`。
  不拆开就会被当成真值，`str(v)` 产出 `<AXValue 0x…> {value = error:…}` 这种垃圾串
  并一路进入模型上下文。
- **返回值个数可能与入参不等**（`flag=1` 时实测直接返回 error 且 count=0）。
  数量对不上必须整批作废、退回逐属性读——错位的字典比慢危险得多。

### 2.3 顺带发现：`has_action` 一直是假

`build_full` 原本用 `get_attr(el, "AXActionNames")` 判 `has_action`。
但 `AXActionNames` **不是可读属性**，正确接口是 `AXUIElementCopyActionNames`。
本机五个应用实测该属性读取一律返回 `-25205`（kAXErrorAttributeUnsupported），
于是 `has_action` 恒为 `False`，连带 `select()` 里「无名但有动作就保留」这条规则
对所有无标题按钮失效。

修复后每个窗口稳定多出 3 个节点，正是标题栏的关闭 / 最小化 / 全屏按钮
（实测这三个按钮确实没有 `AXTitle`），此前它们对模型完全不可见：

| 窗口 | 修复前 | 修复后 |
|---|---|---|
| Antigravity | 3 | 6 |
| Google Chrome | 19 | 22 |
| 计算器 | 22 | 25 |
| Ghostty | 4 | 7 |
| 活动监视器 | 26 | 29 |

这条属于**数据正确性**缺陷而非性能项：三个按钮一直存在、一直可点，
只是从不出现。用动作查询替换属性读，耗时没有增加（动作查询本身 0.1ms/元素，
而原实现付的是一次注定失败的 IPC）。

## 3. 已落地的七处改动

1. `capture.py`：CG 直取优先 + `screencapture` 回退。回退条件包括窗口不在屏上、
   编码失败、以及**纯色帧**——macOS 15 起对未授权/受保护窗口会返回「尺寸正确、
   内容全黑」的图而不是 `nil`，只比文件大小挡不住（纯黑 3360x2050 的 PNG 有 122KB）。
   空白检测抽样 4096 像素，实测 0.08ms。同时在 `finally` 里显式释放 `CGImage`。
2. `capture.py`：`max_dimension` 编码档位（`kCGImageDestinationImageMaxPixelSize`），
   默认 0 = 不降采样，输出与旧版逐字节相同；CLI 回退路径无法缩放时
   `max_dimension_applied=false` 如实上报，不假装生效。
3. `provider.py`：`get_attrs()` 批量读 + `_Builder._prefetch()` 预取，失败静默退回。
4. `provider.py`：`has_action` 改用 `actions_of()`，即 `AXUIElementCopyActionNames`。
5. `query.py` + `mcp_server.get_ui_tree(query=...)`：定向查找落地在**输出侧**——
   命中节点及其祖先链保留，`e*` 编号不重排，`node_count` 仍是全量。
   四通道行为不同：AX / UIA 递归裁剪共用一套，CDP 的扁平列表只筛一层，视觉通道回 `query_ignored`。
6. `coords.py`：注入侧散落的 `sleep` 字面量提成七个命名常量（数值不变，纯可读性）。
7. `capture.py`：`prune_shots` 加硬水位 `SHOT_MAX_FILES=200`，改全目录扫描 + 按 mtime 删最旧。

`tests/test_ax_bulk_attrs.py`（12 项）钉住批量读的四种降级与哨兵归一，
`tests/test_query.py`（19 项）钉住解析/匹配/编号不变/截断/CDP 扁平筛选/视觉忽略，
`tests/test_capture.py` 钉住「快路径真的更快」「纯色必须回退」与水位清理的四条不变量。
全量 532 passed / 5 skipped（Windows 专属用例在 macOS 上跳过）。

## 4. 各项处置结论（原「值得继续做」清单）

**P0 · 编码档位 → 已落地**　`max_dimension` 已接入 `capture_window` / `screenshot` /
`get_ui_tree` / `register_points` 四个入口，走 `kCGImageDestinationImageMaxPixelSize`，
在**编码期**降采样，不额外拷贝整张图。降采样后 `scale` 由输出图宽反推，
`register_points(pixel=true)` 必须传同一档位，否则换算会成倍偏。
CLI 回退路径无法缩放，此时 `max_dimension_applied=false` + `max_dimension_note` 如实上报。
默认 0（不降采样），与旧输出逐字节相同。

**P1 · 定向查找（`query`）**　这是 ocu 最值得抄的设计：给定 `role + title` 或
`identifier`，只走必要的子树，返回 `element_id`，**不截图、不返回全树**。
本仓库已落地**输出侧**那一半：`get_ui_tree(query=...)` 在服务端裁树，
省掉的是上下文 token（计算器 25 节点：3013B → 436B）。**采集侧仍是全量**，
原因写进了 `query.py` 的 docstring：`_Builder.select` 会把表格 Cell/Row 的子节点
文本折叠成 label，采集期无法预判「这棵子树里有没有命中」，按角色预剪会静默漏掉命中项。
要走 ocu 的 `boundedTargetedWalk`（BFS + 节点预算 + 协作式截止 + `stopReason`）
得先把「能否预判」这件事从 `select` 的折叠规则里解耦出来，属于独立一轮的改造。

**P2 · `include_ax` / `include_screenshot` 开关 → 核查后判定不做**　
原提议的前提是「`act` 的回读与视觉降级都会隐式带图」，逐条查过两个前提都不成立：
`act` 从不返回图像（`verify=true` 拿两帧降采样后只算一个标量差，帧本身不出工具面）；
视觉降级路径**带的图就是它的产出**，去掉图只剩一个错误码，不叫优化。
`include_ax=false` 已由 `force_vision=true` 覆盖（并额外写清降级原因）。
真要做只剩「只想要 bounds/scale 不要图」这一种场景，那本质是新工具面的拆分，不是开关。

**P3 · 时序常量化 → 常量已提，运行时不可调（刻意）**　ocu 把
`FOCUS_RECORD_SETTLE=10ms`、`TYPE_CHUNK_DELAY=20ms`、`PRESS_KEY_SETTLE=100ms`
全部提成可调常量，并提供轮询帮助函数替代固定 `sleep`。本仓库的注入侧延时已提成
`coords.py` 里的七个命名常量，但**仍不可在运行时调整**。暂不接环境变量：
现有数值都是真机实测收敛出来的，让调用方随手改只会把「点偏」的归因成本抬高；
确实需要按应用调参时再做，并把默认值写进 `DESIGN.md`。
`wait_change` 是事件驱动，比轮询更好，这部分不需要照搬。

**P4 · 长会话内存纪律 → 已落地**　ocu 每次调用包 `autoreleasepool`，理由很具体：
stdin 读循环上的 pool 从不 drain，截图 bitmap 会一路累积。本仓库对应的问题是
「一次性大图 + 长生命周期引用」：CG 快路径编码完在 `finally` 里显式释放 `CGImage`
（它是惰性的，不释放会一直押着底层 IOSurface）；截图目录加了硬水位
`SHOT_MAX_FILES=200`，改全目录扫描 + 按 mtime 删最旧。两者都有单测钉住。

## 5. 明确不要照搬的

- **私有 SPI**（`SLSHWCaptureWindowList` / SkyLight `SLPSPostEventRecordTo` /
  `CGVirtualDisplay` KVC）。本机 dlsym 直接 `symbol not found`，说明它连
  「同版本 macOS 上稳定可用」都保证不了。收益（6ms vs 147ms）看起来很大，
  但那是**只算抓图、不算编码**的不公平对比——编码才是大头，而编码必须用公开 API。
- **`recoverVisibleWindow`**（unhide / activate / `open -b` / unminimize / AXRaise）。
  它会抢用户前台，与本仓库 `quiet` 默认开启的理念直接冲突。
- **e2b 的固定三次 LLM 调用 + 纯坐标 grounding**。没有元素身份就没有动作回读，
  也没有「点偏了」的检测能力；它的 `{"type":"string"}` 工具 schema 加
  `re.search(r"\{.*\}")` 兜底解析，是把结构问题推给正则。
- **ocu 的密码管理器 bundle denylist** 只覆盖六款应用，且文档自己承认
  「依赖应用正确标记密码控件」。本仓库的 `AXSecureTextField` 整类脱敏 +
  审计日志脱敏是更可靠的一层，不能退回到名单匹配。

## 6. 复核方式

```bash
.venv/bin/python -m pytest -q                      # 532 passed / 5 skipped
# 快路径与回退的耗时对照（需要一个可见窗口）
.venv/bin/python - <<'PY'
import sys, time; sys.path.insert(0, "src")
import Quartz
from computer_use.vision import capture
w = [x for x in Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
     if x.get("kCGWindowLayer") == 0][0]
for forced in (False, True):
    capture._FORCE_CLI_CAPTURE = forced
    t0 = time.perf_counter(); cap = capture.capture_window(w["kCGWindowNumber"])
    print("CLI" if forced else "CG ", round((time.perf_counter()-t0)*1000), "ms",
          cap.pixel_width, "x", cap.pixel_height, "scale", round(cap.scale, 3))
PY
```
