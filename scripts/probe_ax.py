#!/usr/bin/env python3
"""最小原型：验证 AX 树读取与裁剪链路。

用法（必须在已授予辅助功能权限的终端里运行）：
    /usr/bin/python3 scripts/probe_ax.py              # 列出窗口
    /usr/bin/python3 scripts/probe_ax.py <pid>        # 打印该进程的压缩树
    /usr/bin/python3 scripts/probe_ax.py --tree <pid> # 带缩进的树形输出

注意：系统自带 python3 已内置 pyobjc（ApplicationServices / Quartz），
无需安装依赖即可运行，适合在授权调试阶段使用。
"""

from __future__ import annotations

import argparse
import sys
import time

sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__file__), "..", "src"))

from computer_use import Role, TreeSnapshot, WindowInfo  # noqa: E402
from computer_use import permissions, windows  # noqa: E402
from computer_use.ax import provider as ax  # noqa: E402


def print_permissions() -> None:
    state = permissions.inspect()
    mark = lambda b: "✓" if b else "✗"  # noqa: E731
    print(f"辅助功能权限 : {mark(state.accessibility)}")
    print(f"屏幕录制权限 : {mark(state.screen_recording)}")
    if not state.accessibility:
        print()
        print("缺少辅助功能权限，AX 树将为空。")
        print(permissions.ACCESSIBILITY_HINT)


def print_windows(limit: int = 30) -> None:
    wins = windows.list_windows()
    print(f"共 {len(wins)} 个普通窗口\n")
    header = f"{'window_id':>10}  {'pid':>7}  {'应用':<18} {'标题':<34} 边界"
    print(header)
    print("-" * len(header))
    for w in wins[:limit]:
        title = (w.title or "<无标题>")[:32]
        b = w.bounds
        print(
            f"{w.window_id:>10}  {w.pid:>7}  {w.app[:18]:<18} {title:<34} "
            f"({b.x:.0f},{b.y:.0f}) {b.width:.0f}x{b.height:.0f}"
        )
    if len(wins) > limit:
        print(f"... 其余 {len(wins) - limit} 个已省略")


def dump_tree(snap: TreeSnapshot, elements: list) -> None:
    print(f"通道={snap.channel} 节点数={snap.node_count} 截断={snap.truncated} "
          f"耗时={snap.elapsed_ms:.1f}ms")
    print(f"可寻址元素数={sum(1 for e in elements if e is not None)}")
    print()

    def rec(nodes, depth: int = 0) -> None:
        for n in nodes:
            pad = "  " * depth
            extra = []
            if n.value is not None:
                extra.append(f'value="{n.value[:40]}"')
            if not n.enabled:
                extra.append("disabled")
            if n.focused:
                extra.append("focused")
            if n.bounds:
                extra.append(f"[{n.bounds.width:.0f}x{n.bounds.height:.0f}]")
            suffix = ("  " + " ".join(extra)) if extra else ""
            print(f"{pad}{n.element_id:<5} {str(n.role):<12} {n.label[:50]}{suffix}")
            if n.children:
                rec(n.children, depth + 1)

    rec(snap.roots)


def main() -> int:
    ap = argparse.ArgumentParser(description="AX 树探测工具")
    ap.add_argument("pid", nargs="?", type=int, help="目标进程 PID")
    ap.add_argument("--tree", action="store_true", help="以树形缩进输出")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--limit", type=int, default=30, help="窗口列表条数上限")
    args = ap.parse_args()

    if args.pid is None:
        print_permissions()
        print()
        print_windows(args.limit)
        return 0

    permissions.require_accessibility()

    started = time.perf_counter()
    snap, elements = ax.snapshot(args.pid)
    total = (time.perf_counter() - started) * 1000

    if args.json:
        import json

        print(json.dumps(snap.to_dict(), ensure_ascii=False, indent=2))
    elif args.tree:
        dump_tree(snap, elements)
    else:
        print(f"pid={args.pid} 节点数={snap.node_count} 截断={snap.truncated} "
              f"采集={snap.elapsed_ms:.1f}ms 总计={total:.1f}ms")
        for n in snap.roots:
            print(f"  {n.element_id} {str(n.role):<12} {n.label[:60]}")

    if snap.node_count == 0:
        print()
        print("树为空。常见原因：")
        print("  1. 该进程不是 GUI 应用（无窗口）")
        print("  2. 进程未暴露无障碍树（部分 Electron 应用需在设置中开启）")
        print("  3. 缺少辅助功能权限")
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())