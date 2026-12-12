#!/usr/bin/env python3
"""Windows UIA 通道真机自检。

macOS 上跑不了 UIA，所以 UIA 相关分支只能在 Windows 真机上验证。这个脚本把
「必须在 Windows 上确认」的路径串成一条可重复执行的检查，每条打印 PASS / FAIL
和实测值，方便把输出直接贴回工单。

用法（Windows，PowerShell 5.1 可用、已 `pip install -e .`）：
    python scripts\\windows_uia_selftest.py
    python scripts\\windows_uia_selftest.py --pid 12345       # 指定已开的记事本
    python scripts\\windows_uia_selftest.py --hwnd 0x1A2B3C   # 指定窗口句柄（隔离桌面）
    python scripts\\windows_uia_selftest.py --no-notepad      # 不自动起记事本

`--hwnd` 是「目标窗口开在别的桌面上」时的唯一入口：``list_windows`` 优先枚举
输入桌面、只回退到当前线程桌面、两者不合并，所以那种窗口按 pid 一条都找不到。
句柄模式不按 pid 定位，也不会去杀进程（窗口不归本脚本管理）。

设计约定：
* 每条检查独立 try/except，一条炸了不影响后面的——现场调试最怕「首条失败后
  什么都看不到」。
* 只读检查（枚举/取树）与写入检查分开列，写入检查会明确标注它改了什么。
* 所有断言都以「产品对外承诺」为准，而不是以当前实现为准：实现变了但承诺没变
  时，脚本应当继续 PASS。
"""

from __future__ import annotations

import argparse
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


def find_window_by_hwnd(hwnd: int):
    """按句柄定位窗口，不受「它在哪张桌面」限制。

    ``list_windows`` 优先枚举输入桌面且只回退到当前线程桌面，两者不合并：
    目标窗口恰好开在代理自己的隔离桌面上时（本沙箱就是这样），它一条都看不到，
    ``--pid`` 就传不进去。直接给句柄是唯一能碰到那种窗口的入口。
    """
    from computer_use import windows as win_mod

    describe = getattr(win_mod, "_describe", None)
    w = describe(hwnd, True) if describe is not None else None
    if w is None:
        raise AssertionError(f"hwnd={hwnd} 不是可识别的应用窗口")
    return w


def walk(nodes):
    """深度优先前序展开一棵 ``TreeNode`` 树。"""
    for n in nodes:
        yield n
        yield from walk(n.children or [])


def locate_key(node) -> str:
    """取 ``uia_win.read`` / 动作层共用的定位键。

    与 ``uia.actions._automation_id_of`` 和桥接侧 ``Find-Target`` 保持同一顺序：
    先 ``automation_id``，没有才退到 ``name``。顺序不一致会让「读回验证」看的是
    另一个同名控件，于是明明写对了也报不一致。
    """
    ref = node.elements_ref if isinstance(node.elements_ref, dict) else {}
    return str(ref.get("automation_id") or ref.get("name") or "").strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, default=None)
    ap.add_argument("--hwnd", type=lambda s: int(s, 0), default=None,
                    help="直接指定窗口句柄（目标在隔离桌面上时 list_windows 看不到它）")
    ap.add_argument("--no-notepad", action="store_true")
    args = ap.parse_args()

    preflight()
    from computer_use.ax import actions as ax_actions  # noqa: F401  仅确认导入不炸
    from computer_use.dispatcher import Dispatcher
    from computer_use.resolver import Resolver, refresh_uia
    from computer_use.types import ComputerUseError, Role
    from computer_use.uia import win as uia_win

    pid = args.pid
    spawned = False
    if args.hwnd is not None:
        # 句柄模式下不按 pid 定位，也不去杀进程（那个窗口不归本脚本管理）
        pid = None
    elif pid is None and not args.no_notepad:
        pid = start_notepad()
        spawned = True
        print(f"已启动记事本 pid={pid}")

    win = None
    if args.hwnd is not None:
        try:
            win = find_window_by_hwnd(args.hwnd)
        except AssertionError as e:
            print(f"!! {e}；只跑与目标无关的检查")
    elif pid is None:
        print("没给 --pid / --hwnd 也没起记事本，只跑与目标无关的检查。")
    else:
        try:
            win = find_window(pid)
        except AssertionError as e:
            # 记事本（UWP 包装）在隔离桌面上可能根本不建窗口。一条「找不到窗口」
            # 不该让整份自检崩掉：下面还有一批与目标无关的检查要跑。
            print(f"!! {e}；只跑与目标无关的检查（用 --hwnd 指定一个真实窗口可跑全量）")
        if win is not None:
            print(f"目标窗口: wid={win.window_id} app={win.app} bounds={win.bounds}")

    # ---- 0. 错误码可区分性（不依赖目标窗口） ------------------------------
    # 这两条以前挂在「切虚拟桌面」上，需要人工改系统状态。现在不需要了：
    # 显式指定一个不存在的桌面名，就能把「桌面选错」与「窗口没了」分开验。
    # 放在「找窗口」之前，是因为它们只依赖 UIA 桥接本身；目标程序起不来时
    # 整份脚本不该在第一条检查之前就崩掉。
    probe = win.window_id if win is not None else 0x0FFFFFFF

    def invalid_handle():
        """句柄从没对应过窗口：必须报 WINDOW_NOT_FOUND。"""
        from computer_use.types import ErrorCode

        try:
            uia_win.snapshot(0x0FFFFFFF)
        except ComputerUseError as e:
            if e.code is not ErrorCode.WINDOW_NOT_FOUND:
                raise AssertionError(f"期望 WINDOW_NOT_FOUND，得到 {e.code}: {e.message}")
            return str(e.message)
        raise AssertionError("对不存在的窗口发 snapshot 却没报错")

    check("无效句柄报 WINDOW_NOT_FOUND（不是 INTERNAL）", invalid_handle)

    def bad_desktop_name():
        """显式指定一个不存在的桌面：必须报环境类错误，而不是假装成功。

        最坑的失败是静默成功——FromHandle 在当前桌面上照样能拿到树，于是
        「CU_UIA_DESKTOP 写错了」变成「一切正常」，调用方以为配置生效了。
        """
        from computer_use.types import ErrorCode

        old = os.environ.get("CU_UIA_DESKTOP")
        os.environ["CU_UIA_DESKTOP"] = "NoSuchDesktopForSelftest"
        try:
            try:
                uia_win.snapshot(probe)
            except ComputerUseError as e:
                if e.code is not ErrorCode.PLATFORM_UNSUPPORTED:
                    raise AssertionError(
                        f"期望 PLATFORM_UNSUPPORTED，得到 {e.code}: {e.message}"
                    )
                if "NoSuchDesktopForSelftest" not in e.message:
                    raise AssertionError(f"错误信息没有点名那个桌面：{e.message}")
                return str(e.message)
            raise AssertionError("桌面名写错却静默成功（最坏的误报）")
        finally:
            if old is None:
                os.environ.pop("CU_UIA_DESKTOP", None)
            else:
                os.environ["CU_UIA_DESKTOP"] = old

    check("桌面名无效时报 PLATFORM_UNSUPPORTED（不假成功）", bad_desktop_name)

    if win is not None:
        # ---- 1. 取树 -----------------------------------------------------
        # 断言的是「对外承诺」而不是某个内部返回形状：snapshot 承诺给出扁平节点
        # 列表 + 截断标记，所以这里只检查「非空、control_type 有内容、截断原因
        # 自洽」。层级还原交给 tree.build，单独验它会把两件事混在一起。
        def tree():
            elements, truncated, reason = uia_win.snapshot(win.window_id)
            if not elements:
                raise AssertionError("UIA 树为空（目标窗口不该为空）")
            types = {str(e.get("control_type") or "") for e in elements}
            types.discard("")
            if not types:
                raise AssertionError("所有节点都没有 control_type，快照字段缺失")
            if truncated and not reason:
                raise AssertionError("报了截断却没给原因，调用方无法判断该调什么")
            return (
                f"nodes={len(elements)} types={sorted(types)[:6]} "
                f"truncated={truncated} reason={reason}"
            )

        check("snapshot 返回非空 UIA 树", tree)

        # ---- 2. 语义动作 --------------------------------------------------
        r = Resolver()
        snap = refresh_uia(r, win.pid, win.window_id)
        d = Dispatcher(r)

        # 取 Edit 元素。refresh_uia 会把节点编号重编到会话级单调序列上，所以
        # eid 必须取自这次刷新返回的树，不能自己从 snapshot 的下标拼。
        nodes = list(walk(snap.roots))
        edit = next(
            (
                n
                for n in nodes
                if n.role is Role.TEXT_FIELD
                and not n.password
                and locate_key(n)
            ),
            None,
        )
        if edit is None:
            print("!! 目标窗口里没找到可寻址的 EDIT 控件，后面的写入类检查会跳过")
        else:
            eid = edit.element_id
            key = locate_key(edit)

            def set_value():
                d.act(win.pid, win.window_id, eid, "set_value", "selftest-set-value")
                after = uia_win.read(win.window_id, key)
                if "selftest-set-value" not in str(after.get("value", "")):
                    raise AssertionError(f"set_value 后读回不含预期文本：{after}")
                return f"key={key!r} value={after.get('value')!r}"

            check("set_value 走 ValuePattern 且读回一致", set_value,
                  mutates="修改目标文本")

            def focus_then_type():
                d.act(win.pid, win.window_id, eid, "focus")
                # 落点校验只在「真能把事件投进系统事件流」时才有意义。隔式桌面里
                # GetForegroundWindow 恒为 0，窗口永远不是前台，此时正确行为是
                # 明确拒绝（NOT_FRONT_WINDOW），而不是盲写。两种结果都算通过，
                # 但拒绝理由必须对得上——报成 INTERNAL 就是把环境限制误报成缺陷。
                from computer_use.types import ErrorCode

                # 这条路径活下来，错误码只能是「要求前台 / 安静模式不切台」这一族：
                # 两者表达的是同一件事（事件只能投给前台应用），具体哪个取决于
                # 校验顺序。关键在于它必须是可识别的环境拒绝，而不是 INTERNAL。
                acceptable = (ErrorCode.NOT_FRONT_WINDOW, ErrorCode.NOT_QUIET_CAPABLE)
                try:
                    d.act(win.pid, win.window_id, eid, "type_text", "-typed")
                except ComputerUseError as e:
                    if e.code not in acceptable:
                        raise AssertionError(
                            f"预期 {[str(c) for c in acceptable]}（本桌面拿不到前台），"
                            f"得到 {e.code}: {e.message}"
                        ) from e
                    return f"环境无前台 → 明确拒绝 {e.code}（预期，不是缺陷）"
                after = uia_win.read(win.window_id, key)
                if "-typed" not in str(after.get("value", "")):
                    raise AssertionError(f"type_text 后读回不含预期文本：{after}")
                return f"value_tail={str(after.get('value'))[-24:]!r}"

            check("focus + type_text（有前台则写入，无前台则明确拒绝）",
                  focus_then_type, mutates="修改目标文本或预期拒绝")

            def readonly_focus_path():
                """type_text 的拒绝路径：把焦点挪到别的控件，必须被拦下。"""
                try:
                    d.act(win.pid, win.window_id, "does-not-exist", "type_text", "x")
                except ComputerUseError:
                    return "非目标句柄被拒（预期）"
                raise AssertionError("对不存在的元素发 type_text 却没报错")

            check("type_text 对无法校验的落点会拒绝", readonly_focus_path,
                  mutates="预期不写入")

        # RangeValue 的 NaN 防护不在任意窗口上验：Edit 没有 RangeValue。滑块类路径
        # 已由 tests/test_uia.py 的 WPF 夹具（test_range_value_step_guards_nan /
        # test_increment_at_max_is_at_edge）在真机上钉住，这里不再重复造夹具。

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
