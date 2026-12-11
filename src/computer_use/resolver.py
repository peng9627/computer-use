"""element_id → Target 解析与缓存。

ID 规则见 DESIGN.md：会话内唯一，跨刷新不保证稳定。
失效时返回 STALE_ELEMENT，而不是抛出模糊错误。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from .ax import provider as ax_provider
from .types import (
    Channel,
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

    def __init__(self, ttl_sec: float = 30.0) -> None:
        self._by_scope: dict[tuple[int, int | None], dict[str, _Entry]] = {}
        self._ax_refs: dict[tuple[int, int | None], list] = {}
        self._ttl = ttl_sec
        self.stats = ResolverStats()

    # -- 写入 ---------------------------------------------------------------

    def load_ax(self, pid: int, window_id: int | None, snap: TreeSnapshot, elements: list) -> None:
        scope = (pid, window_id)
        table: dict[str, _Entry] = {}
        refs = elements
        self._walk(snap.roots, table)
        self._by_scope[scope] = table
        self._ax_refs[scope] = refs

    def _walk(self, nodes: list[TreeNode], table: dict[str, _Entry]) -> None:
        now = time.time()
        for n in nodes:
            table[n.element_id] = _Entry(
                target=Target(
                    kind="ax",
                    element_id=n.element_id,
                    role=n.role,
                    label=n.label or n.value or "",
                    bounds=n.bounds,
                    channel="ax",
                ),
                created_at=now,
            )
            if n.children:
                self._walk(n.children, table)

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
            entry.target.native = self._ax_element(scope, element_id)
        return entry.target

    def _ax_element(self, scope: tuple[int, int | None], element_id: str):
        refs = self._ax_refs.get(scope) or []
        try:
            idx = int(element_id.lstrip("e"))
        except ValueError:
            return None
        if 0 <= idx < len(refs):
            return refs[idx]
        return None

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
) -> TreeSnapshot:
    """采集 AX 树并写入 resolver。

    window_id 不为空时只采集该窗口：多窗口应用（访达）全量展开可达十万级 IPC，
    按窗口采集能把 11s 降到 0.6s，并且避免把别的窗口的元素混进同一 ID 空间。

    adopt_window 表示 window_id 是调用方按 pid 自动推断出来的（不是用户显式指定），
    窗口定位失败时应当报错而不是退回全应用采集。
    """
    snap, elements = ax_provider.snapshot(pid, window_id=window_id, adopt_window=adopt_window)
    resolver.load_ax(pid, window_id, snap, elements)
    return snap