"""AXObserver：增量变更订阅。

为什么需要它：访达一个窗口 544 个节点要 6.8s，这时间**全是 AX IPC 的固有成本**，
不是噪声，光靠裁剪优化不下去。真实场景里调用方更常见的诉求是「等界面变完再读」，
而不是「每次都把整棵树拉一遍」。所以：

* ``wait_change(pid, ...)`` 订阅一组通知，阻塞到有事件或超时——替代固定 sleep；
* 事件里带上受影响的元素引用，调用方可以只重读那一棵子树。

设计上的三个取舍：

1. **用 run loop 而不是自建线程轮询**：AXObserver 依赖 CFRunLoop 分发回调，
   轮询既不准又费 CPU。这里在调用线程里临时跑一个 ``CFRunLoopRunInMode`` 循环。
2. **超时是必须的**：AX 通知会漏（应用不响应、元素被替换）。任何等待都必须
   有上限，否则调用方会挂死——默认 3s，到点返回 ``timed_out=True``。
3. **回调只做最小工作**：回调运行在 AX 的分发线程上，在里面做 IPC 会死锁。
   所以只把通知名和元素引用塞进队列，真正的处理留给调用方。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..types import ComputerUseError, ErrorCode

#: 常用的可订阅通知。名字就是 AX 的字符串常量，避免各版本常量缺失导致的 ImportError。
NOTIFICATIONS: tuple[str, ...] = (
    "AXValueChanged",
    "AXTitleChanged",
    "AXUIElementDestroyed",
    "AXFocusedUIElementChanged",
    "AXWindowCreated",
    "AXWindowMoved",
    "AXWindowResized",
    "AXSelectedChildrenChanged",
    "AXLayoutChanged",
)

#: 默认等待上限。超过这个时间没事件就返回，调用方自己决定是重读还是放弃。
DEFAULT_TIMEOUT = 3.0


@dataclass
class Change:
    """一次通知。``element`` 是 AXUIElement 引用，可以直接交给 provider 读属性。"""

    notification: str
    element: Any = None
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "notification": self.notification,
            "element": None if self.element is None else f"<AXUIElement {id(self.element):x}>",
            "at": round(self.at, 3),
        }


def _AS():
    try:
        import ApplicationServices as AS
    except ImportError as e:
        raise ComputerUseError(
            ErrorCode.INTERNAL,
            "缺少 pyobjc-framework-ApplicationServices",
            "pip install pyobjc-framework-ApplicationServices",
        ) from e
    return AS


def _CF():
    try:
        import CoreFoundation as CF
    except ImportError as e:
        raise ComputerUseError(ErrorCode.INTERNAL, "缺少 pyobjc-framework-CoreFoundation") from e
    return CF


def _wrap_callback(fn):
    """把普通 Python 函数变成 ``AXObserverCreate`` 接受的 C 回调。

    PyObjC 13.1 已为 ``AXObserverCreate`` 声明了 callable 元数据
    （``full_signature = ii^?^^{__AXObserver=}``），但它**不会**自动包装裸
    函数，直接传会报 “Callable argument is not a PyObjC closure”。
    正确的做法是用 ``objc.callbackFor`` 按该方法自己的元数据注册：

    * ``objc.function(...)`` 手工拼原型 —— 不可用，``objc.function`` 是
      抽象类型，实例化直接 TypeError；
    * ``objc.callableWithArguments`` —— 13.1 已移除。

    注意 ``callable_retained=True``：PyObjC 会持有回调的引用，但仍需在
    ``Observer`` 上保留 ``self._callback``，避免 GC 在乱序时机介入。

    ⚠️ 实测陷阱：只有一个**全新构造、未被复用**的 ``callbackFor`` 包装件
    能被接受。同一个包装件第二次传给 ``AXObserverCreate`` 会报
    “Callable argument is not a PyObjC closure”；``callbackPointer()``
    转成整型地址、或从 ``pyobjc_closure`` 取 PyCapsule，也都不行。
    所以这里每次都重新构造，并把包装件与闭包都挂在 Observer 上保活。
    """
    import objc

    fn = objc.callbackFor(_AS().AXObserverCreate)(fn)
    return fn, fn.pyobjc_closure


class Observer:
    """一个进程的 AX 通知订阅。

    用法::

        with Observer(pid) as ob:
            ob.add(element)                  # 订阅某元素（通常是 AX 窗口）
            changes = ob.run(timeout=2.0)    # 阻塞到有事件或超时
    """

    def __init__(self, pid: int, notifications: tuple[str, ...] = NOTIFICATIONS) -> None:
        AS = _AS()
        self.pid = pid
        self._AS = AS
        self._notifications = notifications
        self._events: list[Change] = []
        self._refs: list[Any] = []  # 保持回调与元素的强引用，否则会被回收
        self._observer = None

        def _callback(observer, element, notification, info):
            # 只入队，不做任何 IPC：回调跑在 AX 分发线程上
            self._events.append(Change(notification=str(notification), element=element))

        # 三份引用都要留住：包装函数 / 闭包（PyCapsule）/ 元素
        _raw = _wrap_callback(_callback)
        self._raw_callback = _raw
        self._callback = _raw[0]
        self._closure = _raw[1]
        try:
            err, obs = AS.AXObserverCreate(pid, self._callback, None)
        except TypeError as e:
            raise ComputerUseError(
                ErrorCode.INTERNAL,
                f"AXObserverCreate 回调注册失败：{e}",
                "PyObjC 版本差异；可回退到轮询",
            ) from e
        if err != 0 or obs is None:
            raise ComputerUseError(
                ErrorCode.INTERNAL,
                f"AXObserverCreate({pid}) 失败，错误码 {err}",
                "应用可能已退出，或没有辅助功能权限",
            )
        self._observer = obs

    # -- 订阅 ------------------------------------------------------------

    def add(self, element: Any, notifications: tuple[str, ...] | None = None) -> int:
        """订阅元素上的通知，返回实际注册成功的条数。

        个别通知在某些元素上不被支持（返回 -25205 kAXErrorNotificationUnsupported），
        这是正常情况，跳过即可——不能因此让整次订阅失败。
        """
        AS = self._AS
        ok = 0
        self._refs.append(element)
        for n in notifications or self._notifications:
            try:
                err = AS.AXObserverAddNotification(self._observer, element, n, None)
            except Exception:
                continue
            if int(err) == 0:
                ok += 1
        return ok

    def add_app(self) -> int:
        """订阅整个应用（拿到窗口创建/切换等应用级事件）。

        必须走 ``provider.app_element()`` 而不是直接 ``AXUIElementCreateApplication``：
        后者不会设消息超时，而``AXObserverAddNotification`` 会向目标进程发 IPC。
        应用卡死时这次订阅会无限期阻塞，把 MCP 工作线程卡死；
        ``wait_change`` 的 ``timeout`` 只约束**事件循环**，约束不了登记阶段。
        """
        from .provider import app_element

        return self.add(app_element(self.pid))

    # -- 等待 ------------------------------------------------------------

    def run(self, timeout: float = DEFAULT_TIMEOUT) -> tuple[list[Change], bool]:
        """跑事件循环，直到收到事件或超时。返回 (事件列表, 是否超时)。"""
        CF = _CF()
        AS = self._AS
        if self._observer is None:
            raise ComputerUseError(ErrorCode.INTERNAL, "Observer 未初始化")

        deadline = time.monotonic() + max(0.0, timeout)
        run_loop = CF.CFRunLoopGetCurrent()
        source = AS.AXObserverGetRunLoopSource(self._observer)
        CF.CFRunLoopAddSource(run_loop, source, CF.kCFRunLoopDefaultMode)
        try:
            while not self._events:
                left = deadline - time.monotonic()
                if left <= 0:
                    return [], True
                # 分片跑，保证 deadline 是硬上限（单次 50ms，响应及时且不空转）
                CF.CFRunLoopRunInMode(CF.kCFRunLoopDefaultMode, min(0.05, left), True)
            return list(self._events), False
        finally:
            CF.CFRunLoopRemoveSource(run_loop, source, CF.kCFRunLoopDefaultMode)

    def drain(self) -> list[Change]:
        """取走已累积的事件（非阻塞）。"""
        out, self._events = self._events, []
        return out

    # -- 生命周期 --------------------------------------------------------

    def close(self) -> None:
        self._refs.clear()
        self._observer = None

    def __enter__(self) -> "Observer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def wait_change(
    pid: int,
    element: Any = None,
    timeout: float = DEFAULT_TIMEOUT,
    notifications: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """便捷入口：订阅 ``element``（不给则订阅整个应用）并等待一次变更。

    返回值刻意做成可序列化的 dict，直接给 MCP 调用方用。
    """
    with Observer(pid, notifications or NOTIFICATIONS) as ob:
        if element is None:
            registered = ob.add_app()
        else:
            registered = ob.add(element, notifications)
        if registered == 0:
            raise ComputerUseError(
                ErrorCode.ACTION_UNSUPPORTED,
                "没有成功订阅任何通知",
                "该元素可能不支持这些通知；改用轮询或直接重取树",
            )
        changes, timed_out = ob.run(timeout)
    return {
        "pid": pid,
        "registered": registered,
        "timed_out": timed_out,
        "count": len(changes),
        "changes": [c.to_dict() for c in changes],
    }
