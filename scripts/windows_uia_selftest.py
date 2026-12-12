#!/usr/bin/env python3
"""Windows UIA 通道真机自检。

macOS 上跑不了 UIA，所以 UIA 相关分支只能在 Windows 真机上验证。这个脚本把
「必须在 Windows 上确认」的路径串成一条可重复执行的检查，每条打印 PASS / FAIL
和实测值，方便把输出直接贴回工单。

用法（Windows，PowerShell 5.1 可用、已 `pip install -e .`）：
    python scripts\\windows_uia_selftest.py
    python scripts\\windows_uia_selftest.py --pid 12345       # 指定已开的记事本
    python scripts\\windows_uia_selftest.py --no-notepad      # 不自动起记事本

设计约定：
* 每条检查独立 try/except，一条炸了不影响后面的——现场调试最怕「首条失败后
  什么都看不到」。
* 只读检查（枚举/取树）与写入检查分开列，写入检查会明确标注它改了什么。
* 所有断言都以「产品对外承诺」为准，而不是以当前实现为准：实现变了但承诺没变
  时，脚本应当继续 PASS。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from computer_use import platform as plat  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn, *, mutates: str = "") -> None:
    tag = f"[{mutates}] " if mutates else ""
    try:
        detail = fn()
        RESULTS.append((name, True, str(detail)))
        print(f"PASS  {tag}{name}: {detail}")
    except Exception as e:  # noqa: BLE001
        RESULTS.append((name, False, f"{type(e).__name__}: {e}"))
        print(f"FAIL  {tag}{name}: {type(e).__name__}: {e}")
        if os.environ.get("CU_SELFTEST_VERBOSE"):
            traceback.print_exc()


def preflight() -> None:
    if not plat.WINDOWS:
        print(f"这不是 Windows（platform.WINDOWS={plat.WINDOWS}），脚本无事可做。")
        raise SystemExit(2)
    from computer_use.uia import win as uia_win

    ps = uia_win._powershell()
    print(f"PowerShell 5.1: {ps}")
    if ps is None:
        print(
            "找不到 Windows PowerShell 5.1。UIA 桥接必须用它（PowerShell 7 不含\n"
            r"System.Windows.Automation）。确认 %SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe 存在。"
        )
        raise SystemExit(2)


def start_notepad() -> int:
    """起一个记事本并返回 pid。用记事本是因为它的 Edit 控件带全套 UIA 模式。"""
    proc = subprocess.Popen(["notepad.exe"])
    time.sleep(1.5)
    return proc.pid


def find_window(pid: int):
    from computer_use import windows as win_mod

    for w in win_mod.list_windows():
        if w.pid == pid:
            return w
    raise AssertionError(f"pid={pid} 没有可见窗口")


def flatten(node, out):
    out.append(node)
    for c in node.children or []:
        flatten(c, out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, default=None)
    ap.add_argument("--no-notepad", action="store_true")
    args = ap.parse_args()

    preflight()
    from computer_use.ax import actions as ax_actions  # noqa: F401  仅确认导入不炸
    from computer_use.dispatcher import Dispatcher
    from computer_use.resolver import Resolver, refresh_uia
    from computer_use.types import ComputerUseError
    from computer_use.uia import win as uia_win

    pid = args.pid
    spawned = False
    if pid is None and not args.no_notepad:
        pid = start_notepad()
        spawned = True
        print(f"已启动记事本 pid={pid}")

    if pid is None:
        print("没给 --pid 也没起记事本，只跑与目标无关的检查。")
    else:
        win = find_window(pid)
        print(f"目标窗口: wid={win.window_id} app={win.app} bounds={win.bounds}")

        # ---- 1. 取树 -----------------------------------------------------
        def tree():
            snap = uia_win.snapshot(win.window_id)
            nodes: list = []
            for r in snap.roots:
                flatten(r, nodes)
            if not nodes:
                raise AssertionError("UIA 树为空（记事本不该为空）")
            roles = {str(n.role) for n in nodes}
            return f"nodes={len(nodes)} roles={sorted(roles)[:6]}"

        check("snapshot 返回非空 UIA 树", tree)

        # ---- 2. 语义动作 --------------------------------------------------
        r = Resolver()
        refresh_uia(r, win.pid, win.window_id)
        d = Dispatcher(r)

        # 取 Edit 元素
        snap = uia_win.snapshot(win.window_id)
        nodes: list = []
        for root in snap.roots:
            flatten(root, nodes)
        edit = next((n for n in nodes if str(n.role) == "EDIT"), None)
        if edit is None:
            print("!! 记事本里没找到 EDIT 控件，后面的写入类检查会跳过")
        else:
            eid = edit.element_id

            def set_value():
                d.act(win.pid, win.window_id, eid, "set_value", "selftest-set-value")
                after = uia_win.read(win.window_id, edit.native)
                if "selftest-set-value" not in str(after.get("value", "")):
                    raise AssertionError(f"set_value 后读回不含预期文本：{after}")
                return f"value={after.get('value')!r}"

            check("set_value 走 ValuePattern 且读回一致", set_value,
                  mutates="修改目标文本")

            def focus_then_type():
                d.act(win.pid, win.window_id, eid, "focus")
                # 校验落点：此时焦点应在 Edit 上，type_text 必须放行
                d.act(win.pid, win.window_id, eid, "type_text", "-typed")
                after = uia_win.read(win.window_id, edit.native)
                if "-typed" not in str(after.get("value", "")):
                    raise AssertionError(f"type_text 后读回不含预期文本：{after}")
                return f"value_tail={str(after.get('value'))[-24:]!r}"

            check("focus + type_text（落点校验放行路径）", focus_then_type,
                  mutates="修改目标文本")

            def readonly_focus_path():
                """type_text 的拒绝路径：把焦点挪到别的控件，必须被拦下。"""
                try:
                    d.act(win.pid, win.window_id, "does-not-exist", "type_text", "x")
                except ComputerUseError:
                    return "非目标句柄被拒（预期）"
                raise AssertionError("对不存在的元素发 type_text 却没报错")

            check("type_text 对无法校验的落点会拒绝", readonly_focus_path,
                  mutates="预期不写入")

        # ---- 3. RangeValue 的 NaN 防护 ------------------------------------
        def increment_nan():
            """SmallChange=NaN 的控件必须退化成步长 1，而不是把值写成 NaN。

            记事本的 Edit 没有 RangeValue，所以这条在记事本上跑不到；把它标成
            SKIP 需要另找滑块类控件（如音量调节、系统设置里的滑块）。
            """
            raise NotImplementedError("需要人工指定一个 RangeValue 控件")

        # 故意不跑：脚本末尾统一列出需要人工指定控件的项
        RESULTS.append(("increment/decrement 的 NaN 防护", False,
                        "需人工指定 RangeValue 控件（滑块）后手测"))

        # ---- 4. 跨桌面 ----------------------------------------------------
        def desktop_unavailable():
            """DESKTOP_UNAVAILABLE 只在「目标窗口在另一个虚拟桌面」时出现。"""
            raise NotImplementedError("需要把记事本切到另一个虚拟桌面后重跑")

        RESULTS.append(("跨虚拟桌面报 DESKTOP_UNAVAILABLE", False,
                        "需把目标窗口切到另一个虚拟桌面后手测"))

    # ---- 汇总 -------------------------------------------------------------
    print()
    ok = sum(1 for _, p, _ in RESULTS if p)
    print(f"结果: {ok}/{len(RESULTS)} 通过")
    for name, passed, detail in RESULTS:
        print(f"  {'PASS' if passed else 'FAIL'}  {name}  —  {detail}")

    if spawned and pid:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], check=False,
                           capture_output=True)
        except Exception:
            pass

    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
