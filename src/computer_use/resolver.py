"""element_id → Target 解析与缓存。

ID 规则见 DESIGN.md：会话内唯一，**跨刷新不复用**（同一个编号永远指向同一批快照）。
失效时返回 STALE_ELEMENT，而不是抛出模糊错误；刷新后旧编号立即作废，
绝不能「恰好排在同一位」就静默指到新元素上。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from .ax import provider as ax_provider
from .types import (
    ComputerUseError,
    ErrorCode,
    Rect,
    Role,
    Target,
    TreeSnapshot,
    TreeNode,
)


@dataclass
class _Entry:
    target: Target
    created_at: float


@dataclass
class ResolverStats:
    hits: int = 0
    misses: int = 0
    stale_hits: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses, "stale_hits": self.stale_hits}


class Resolver:
    """按 (pid, window_id) 维护一个 ID 空间。

    多窗口同应用时必须隔离命名空间，否则 e3 到底指哪个窗口的按钮无法确定。
    """

    def __init__(self, ttl_sec: float = 30.0, *, session_ids: bool = False) -> None:
        self._by_scope: dict[tuple[int, int | None], dict[str, _Entry]] = {}
        #: element_id → AX 元素引用。按 ID 存而不是按下标存：
        #: 编号要在多次快照之间唯一，下标会随快照重置而指错元素。
        self._ax_refs: dict[tuple[int, int | None], dict[str, Any]] = {}
        #: 作用域内下一个可用的 e* 序号。跨快照单调递增，**绝不复用**已发出的编号。
        self._ax_next: dict[tuple[int, int | None], int] = {}
        # 工具允许只传 e*，此时所有窗口必须共用一个编号序列。
        self._session_next = 0 if session_ids else None
        self._ttl = ttl_sec
        self.stats = ResolverStats()

    # -- 写入 ---------------------------------------------------------------

    def load_ax(self, pid: int, window_id: int | None, snap: TreeSnapshot, elements: list) -> None:
        """写入一次语义树采集结果（AX 或 UIA，由 ``snap.channel`` 决定）。

        两条不变量，都是踩过的坑：

        1. **`v*` 不能被整表覆盖**。视觉登记是「看图 → 登记坐标」这条链路的产物，
           与 AX 采集互不相干；直接用新表替换整个作用域，会让调用方刚登记完的
           `v3` 在下一次 `get_ui_tree` 后凭空消失（报「不存在于当前树中」）。

        2. **`e*` 编号不复用**。编号由 provider 每次从 `e0` 重新分配，如果这里
           用新表替换，旧的 `e0` 会「复活」并指向刷新后恰好排在第 0 位的元素。
           元素顺序一变就点错东西，而且不报错——这比过期更危险，因为过期至少会拒绝。
           所以每次刷新把本次分配的编号整体平移到新的单调区间上，并把旧编号删掉。
        """
        scope = (pid, window_id)
        table = self._by_scope.setdefault(scope, {})
        refs = self._ax_refs.setdefault(scope, {})

        # 旧 e* 立刻作废：它们的编号属于上一张快照，继续可用就等于允许
        # 「拿旧树里的位置去操作新树」。同一次刷新里重编号后不再复用旧号，
        # 所以作废只是清理，不会影响本次刚分配出来的 ID。
        for eid in [k for k in table if k.startswith("e")]:
            del table[eid]
        for eid in [k for k in refs if k.startswith("e")]:
            del refs[eid]

        base = self._session_next if self._session_next is not None else self._ax_next.get(scope, 0)
        cursor = [base]
        #: 只有语义通道（AX / UIA）才需要记元素引用。视觉与 CDP 的节点
        #: 不经过这里；把 ``ax`` 写死会让 UIA 节点被标成 AX，随后去取一个
        #: 根本不存在的 AXUIElement。
        channel = snap.channel if snap.channel in ("ax", "uia") else "ax"
        self._walk(snap.roots, table, refs, elements, cursor, channel)
        # 按「本次实际发出的节点数」推进，而不是 ``len(elements)``：
        # 两者在正常采集里相等，但树可能被裁剪/截断，用错会让编号区间重叠。
        if self._session_next is not None:
            self._session_next = cursor[0]
        else:
            self._ax_next[scope] = max(cursor[0], base + 1)
        self._by_scope[scope] = table

    def _walk(
        self,
        nodes: list[TreeNode],
        table: dict[str, _Entry],
        refs: dict[str, Any],
        elements: list,
        cursor: list[int],
        channel: str = "ax",
    ) -> None:
        """把 provider 分配的 0 基编号重编到会话级单调序列上。

        ``cursor`` 是单元素可变计数器（下一个可用序号）。用列表而不是返回值，
        是因为深度优先遍历里父子节点共享同一个游标——各自从 ``base`` 起步会撞号。

        provider 每次采集都从 `e0` 开始（它只看本次遍历的下标），所以重编号
        必须在这里做：调用方拿到的树、resolver 里的表、AX 元素引用三者要一致。
        节点是原地改名的，`refresh_ax` 返回的那棵树的 ID 也就是调用方看到的那批。
        """
        now = time.time()
        for n in nodes:
            old = n.element_id
            try:
                src_idx = int(old.lstrip("e"))
            except ValueError:
                src_idx = -1

            # 编号一律按遍历顺序重新发，**任何分支都不保留原编号**。
            # 「找不到引用就沿用旧号」看似无害，实际会覆盖上一张快照的同名条目，
            # 让过期判定失效、旧 ID 静默指到新元素——正是要根除的那个 bug。
            eid = f"e{cursor[0]}"
            cursor[0] += 1
            n.element_id = eid
            if 0 <= src_idx < len(elements):
                refs[eid] = elements[src_idx]
            table[eid] = _Entry(
                target=Target(
                    # kind 描述的是「目标形态」而不是「传输通道」：语义节点
                    # 可以被语义动作处理，也能降级投影成坐标点击。真正的
                    # 传输选择在 dispatcher 里按 channel 分流。
                    kind="ax",
                    element_id=eid,
                    role=n.role,
                    label=n.label or n.value or "",
                    bounds=n.bounds,
                    channel=channel,
                    ax_identity=(n.real_role, n.subrole, n.native_label)
                    if channel == "ax" and n.native_label is not None else None,
                ),
                created_at=now,
            )
            if n.children:
                self._walk(n.children, table, refs, elements, cursor, channel)

    def register_coord(
        self, pid: int, window_id: int, elements: list[tuple[str, Role, str, Rect, float]]
    ) -> dict[str, Target]:
        """注册视觉节点。元素形如 (id, role, label, bounds, confidence)。"""
        scope = (pid, window_id)
        table = self._by_scope.setdefault(scope, {})
        now = time.time()
        out: dict[str, Target] = {}
        for eid, role, label, bounds, conf in elements:
            t = Target(
                kind="coord",
                element_id=eid,
                role=role,
                label=label,
                bounds=bounds,
                channel="vision",
                confidence=conf,
            )
            table[eid] = _Entry(target=t, created_at=now)
            out[eid] = t
        return out

    # -- 读取 ---------------------------------------------------------------

    def resolve(self, pid: int, window_id: int | None, element_id: str) -> Target:
        scope = (pid, window_id)
        table = self._by_scope.get(scope)
        if table is None:
            self.stats.misses += 1
            raise ComputerUseError(
                ErrorCode.STALE_ELEMENT,
                f"作用域 (pid={pid}, window={window_id}) 尚未采集树",
                "先调用 get_ui_tree",
            )

        entry = table.get(element_id)
        if entry is None:
            self.stats.misses += 1
            raise ComputerUseError(
                ErrorCode.STALE_ELEMENT,
                f"元素 {element_id} 不存在于当前树中",
                "元素可能已消失，重新调用 get_ui_tree",
            )

        if time.time() - entry.created_at > self._ttl:
            self.stats.stale_hits += 1
            entry.target.stale = True
            raise ComputerUseError(
                ErrorCode.STALE_ELEMENT,
                f"元素 {element_id} 的缓存已超过 {self._ttl:.0f}s",
                "重新调用 get_ui_tree 获取最新快照",
            )

        self.stats.hits += 1
        if entry.target.kind == "ax":
            # UIA 也走这条：native 是 ``uia.tree.build`` 里的扁平字典
            # （含 automation_id），动作层按 channel 决定怎么用它。
            entry.target.native = self._ax_element(scope, element_id)
        return entry.target

    def _ax_element(self, scope: tuple[int, int | None], element_id: str):
        return (self._ax_refs.get(scope) or {}).get(element_id)

    def prune_stale(self, now: float | None = None) -> int:
        """丢掉超过 TTL 的条目，避免长时间运行后 ID 表只增不减。

        `e*` 每次取树都会被整表覆盖（键复用），但 `v*` 是全局自增的，
        不复用也不清理——只靠 `resolve` 时的惰性判断，表会随登记次数无限增长。
        """
        now = time.time() if now is None else now
        removed = 0
        for scope, table in list(self._by_scope.items()):
            for eid, entry in list(table.items()):
                if now - entry.created_at > self._ttl:
                    del table[eid]
                    self._ax_refs.get(scope, {}).pop(eid, None)
                    removed += 1
            if not table:
                # 整表都过期了：连同 AX 引用一起丢掉，否则下次 resolve 会
                # 拿到「作用域存在但元素不存在」，与「从没采集过」两种情形混淆
                self._by_scope.pop(scope, None)
                self._ax_refs.pop(scope, None)
        return removed

    def invalidate(self, pid: int, window_id: int | None) -> None:
        self._by_scope.pop((pid, window_id), None)
        self._ax_refs.pop((pid, window_id), None)

    def list_ids(self, pid: int, window_id: int | None) -> list[str]:
        return list((self._by_scope.get((pid, window_id)) or {}).keys())


def refresh_ax(
    resolver: Resolver,
    pid: int,
    window_id: int | None,
    adopt_window: bool = False,
    max_depth: int | None = None,
    max_nodes: int | None = None,
    text_limit: int | None = None,
) -> TreeSnapshot:
    """采集 AX 树并写入 resolver。

    window_id 不为空时只采集该窗口：多窗口应用（访达）全量展开可达十万级 IPC，
    按窗口采集能把 11s 降到 0.6s，并且避免把别的窗口的元素混进同一 ID 空间。

    adopt_window 表示 window_id 是调用方按 pid 自动推断出来的（不是用户显式指定），
    窗口定位失败时应当报错而不是退回全应用采集。

    预算参数为 ``None`` 时不传参，直接用 provider 的模块常量（= 历史行为）。
    这样透传链上少一层常量拷贝，也不会在两边默认值被改动时默默跑偏。
    """
    budget: dict[str, int] = {}
    if max_depth is not None:
        budget["max_depth"] = max_depth
    if max_nodes is not None:
        budget["max_nodes"] = max_nodes
    if text_limit is not None:
        budget["text_limit"] = text_limit
    snap, elements = ax_provider.snapshot(
        pid, window_id=window_id, adopt_window=adopt_window, **budget
    )
    resolver.load_ax(pid, window_id, snap, elements)
    return snap


def refresh_uia(
    resolver: Resolver,
    pid: int,
    window_id: int,
    max_nodes: int | None = None,
    text_limit: int | None = None,
) -> TreeSnapshot:
    """采集 UIA 树并写入 resolver。

    与 ``refresh_ax`` 并列而不是合并：两者拿数据的方式差别很大（AX 是逐属性
    IPC 的递归，UIA 是一次性拿整棵子树再在内存里重整），强行抽公共层会把
    两者的裁剪策略混淆。向上它们只共享一个东西：``TreeSnapshot``。

    ``elements`` 传的是 ``uia.tree.build`` 返回的 ``flat``，它的下标与
    ``e*`` 编号一一对应。
    """
    import time

    from .uia import tree as uia_tree
    from .uia import win as uia_win

    started = time.perf_counter()
    elements, truncated, trunc_reason = uia_win.snapshot(
        window_id, max_nodes=max_nodes, text_limit=text_limit
    )
    roots, flat = uia_tree.build(elements)
    snap = TreeSnapshot(
        channel="uia",
        roots=roots,
        truncated=truncated,
        truncated_reason=trunc_reason,
        node_count=len(flat),
        elapsed_ms=(time.perf_counter() - started) * 1000,
    )
    # 交给 resolver 的必须是**原始 dict 列表**而不是 ``flat``：
    # resolver 把 ``refs[eid]`` 原样塞进 ``Target.native``，而 UIA 动作层
    # 要从里面取 ``automation_id`` 去重新定位控件。传 TreeNode 会在
    # ``native["automation_id"]`` 处报 ``'TreeNode' object is not subscriptable``。
    # 两者下标一致（``flat`` 与 ``elements`` 等长同序），所以换过来不影响编号。
    resolver.load_ax(pid, window_id, snap, elements)
    return snap
