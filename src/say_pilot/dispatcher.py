"""通道选择、安全校验与降级。

调用方只调 act()，不关心底层走 AX 还是坐标注入。
降级是能力降级，不是流程分叉。
"""

from __future__ import annotations

import time

from . import windows as win_mod
from . import audit
from .policy import RiskyRules, load_rules
from .voice import barge_in
from .types import (
    Action,
    ActionResult,
    SayPilotError,
    ErrorCode,
    Point,
    Role,
    SEMANTIC_ACTIONS,
    Target,
)

#: 含危险语义的动作词：兜底路径（坐标注入）默认拒绝，需调用方显式 allow_risky=True。
#: 规则本体在 ``policy.DEFAULT_RULES``（支持用户配置叠加），
#: 取当前生效规则请用 ``get_default_rules()`` 或 ``policy.load_rules()``。

#: 坐标注入前要求目标窗口是前台窗口（避免事件落到别的应用）
REQUIRE_FRONT_FOR_INJECTION = True

#: 目标点与窗口边距。太靠近边缘容易点到窗口外。
EDGE_MARGIN = 2.0

#: 语义动作在坐标通道上的等价原语。
#: 语义动作（AX 内部实现）失败时不可能"原样重放"到坐标层，
#: 必须显式规定它退化成什么，否则会抛"坐标通道不支持 press"这种内部错误。
#: 注意 set_value 不在这里：粘贴文本不等于赋值，调用方该用 type_text。
COORD_FALLBACK: dict[str, str] = {
    "press": "click",
    "focus": "activate",
}

#: 在 AX 侧没有实现、只能走键盘/剪贴板通道的动作。
#: 它们对 AX 元素同样合法（例如对 AX TextArea 打字），必须先投影成坐标目标
#: 再交给键盘通道，否则会落到「动作与通道不匹配」的兜底分支并误导排查方向。
_KEY_ACTIONS: tuple[str, ...] = ("type_text", "key_press", "activate")

#: 在 AX 侧没有实现、只能往屏幕注入鼠标事件的动作。
#: 为什么它们对 AX 元素也合法：调用方拿到 AX 节点后完全可能想「用真实鼠标点它」——
#: 例如 AXPress 在某个控件上无响应，或需要触发 hover/按下态。这与 ``press`` 的区别
#: 是语义而不是合法性：``press`` 走 IPC（不要前台），``click`` 走事件流（要前台）。
#: 早期版本没投影，直接报「动作 click 与通道 ax 不匹配」，调用方会以为「这个元素不是 AX 的」，
#: 于是反复重取树，却永远不会成功。
_POINTER_ACTIONS: tuple[str, ...] = (
    "click",
    "right_click",
    "double_click",
    "middle_click",
    "triple_click",
    "scroll",
    "drag",
)

#: 所有「AX 侧无实现、必须投影成坐标目标」的动作。
_PROJECT_TO_COORD: frozenset[str] = frozenset(_KEY_ACTIONS) | frozenset(_POINTER_ACTIONS)

#: 一定需要「目标窗口在前台」的动作。
#:
#: 判据不是动作名好不好听，而是「实现是否把事件投进系统事件流」：
#: CGEventPost 发出的鼠标/键盘事件由**当前前台应用**接收，窗口不在前台就落到别人身上。
#: AX 语义动作走 IPC 直接对元素操作，CDP 在浏览器进程内跑 JS，两者都与前台无关。
#: activate（AXRaise）也不改前台——它只把窗口在**本应用内**提到最前，
#: 跨应用切换前台必须靠 NSRunningApplication.activate，那个我们刻意不做。
_FOREGROUND_ACTIONS: frozenset[str] = frozenset(
    {"click", "right_click", "double_click", "middle_click", "triple_click",
     "scroll", "drag", "type_text", "key_press"}
)


def is_risky(target: Target, rules: RiskyRules | None = None) -> bool:
    """元素标签是否命中危险动作清单。未传 rules 时用进程级默认规则。"""
    r = rules if rules is not None else get_default_rules()
    return r.match(str(target.label)) is not None


def risky_reason(target: Target, rules: RiskyRules | None = None) -> str | None:
    """命中的规则原文；未命中返回 None。用于错误提示里说清"为啥拦"。"""
    r = rules if rules is not None else get_default_rules()
    return r.match(str(target.label))


_default_rules: RiskyRules | None = None


def get_default_rules() -> RiskyRules:
    """惰性加载进程级默认规则；只读一次，避免每次 act 都读磁盘。"""
    global _default_rules
    if _default_rules is None:
        _default_rules = load_rules()
    return _default_rules


def reload_rules(explicit: dict | None = None) -> RiskyRules:
    """重新加载（配置文件改动后无需重启进程）。"""
    global _default_rules
    _default_rules = load_rules(explicit)
    return _default_rules


class Dispatcher:
    def __init__(self, resolver, rules: RiskyRules | None = None) -> None:
        self.resolver = resolver
        #: None 表示“用进程级默认规则”，重新加载后自动生效
        self.rules = rules

    # ------------------------------------------------------------------

    def act(
        self,
        pid: int,
        window_id: int | None,
        element_id: str,
        action: Action,
        value: str | None = None,
        allow_risky: bool = False,
        verify: bool = False,
        quiet: bool = True,
    ) -> ActionResult:
        target = self.resolver.resolve(pid, window_id, element_id)
        barge_in.check()
        return self.dispatch(
            target, pid, window_id, action, value, allow_risky, verify, quiet
        )

    def dispatch(
        self,
        target: Target,
        pid: int,
        window_id: int | None,
        action: Action,
        value: str | None = None,
        allow_risky: bool = False,
        verify: bool = False,
        quiet: bool = True,
    ) -> ActionResult:
        started = time.perf_counter()
        degraded_from_ax = False
        #: 降级说明。AX 失败后动作会被换成别的原语（press→click / focus→activate），
        #: 不加说明调用方会以为原动作真的成功了。None 表示没发生降级。
        degrade_note: str | None = None

        # 审计：先记「尝试」，再执行，结果由 _finish_audit 补记。
        # 必须在这之前落盘——安全闸门拒绝的动作同样要留痕，
        # 否则最需要追溯的那些「被拦下的危险操作」反而没有记录。
        audit.record(
            "attempt",
            pid=pid,
            window_id=window_id,
            element_id=target.element_id,
            kind=target.kind,
            channel=target.channel,
            action=str(action),
            value=audit.redact(str(action), value),
            label=target.label[:120],
            allow_risky=allow_risky,
            quiet=quiet,
            verify=verify,
        )
        try:
            res = self._dispatch_inner(
                target, pid, window_id, action, value, allow_risky, verify, quiet,
                started, degraded_from_ax, degrade_note,
            )
        except SayPilotError as e:
            audit.record(
                "blocked",
                pid=pid,
                window_id=window_id,
                element_id=target.element_id,
                action=str(action),
                error=str(e.code),
                message=e.message,
            )
            raise
        except Exception as e:  # noqa: BLE001 - 未知异常也要留痕
            audit.record(
                "error",
                pid=pid,
                window_id=window_id,
                element_id=target.element_id,
                action=str(action),
                error=type(e).__name__,
                message=str(e),
            )
            raise
        audit.record(
            "done",
            pid=pid,
            window_id=window_id,
            element_id=res.element_id,
            action=res.action,
            channel=res.channel,
            ok=res.ok,
            degraded=res.degraded,
            # 「不确定」必须在审计里可分辨：事后追「为什么提交了两次」时，
            # 看到 ok=true 会以为动作确定成功，看不到那次超时留下的悬念。
            uncertain=res.uncertain or None,
            elapsed_ms=round(res.elapsed_ms, 2),
            point=(f"{res.injected_point.x:.1f},{res.injected_point.y:.1f}"
                   if res.injected_point else None),
        )
        return res

    def _dispatch_inner(
        self,
        target: Target,
        pid: int,
        window_id: int | None,
        action: Action,
        value: str | None,
        allow_risky: bool,
        verify: bool,
        quiet: bool,
        started: float,
        degraded_from_ax: bool,
        degrade_note: str | None,
    ) -> ActionResult:
        if target.channel == "ax" and target.ax_identity is not None:
            from .ax.provider import validate_target

            validate_target(target)

        # 0) UIA 的 scroll 有语义实现（``ScrollPattern``），走它就不必抢前台。
        #    为什么单独一支而不是把 scroll 塞进 SEMANTIC_ACTIONS：AX 侧没有等价物
        #    （macOS 滚屏只能注入滚轮事件），放进去会让 macOS 的滚动走进一条
        #    立刻失败、又没有坐标原语可降级的死路。
        #    失败时不静默降级：滚轮注入要前台，那正是这条路要避免的事。
        #    只有调用方显式 ``quiet=false``（已同意打扰）才落到坐标通道。
        if action == "scroll" and target.kind == "ax" and target.channel == "uia":
            if window_id is None:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE,
                    "UIA 滚动需要 window_id 才能定位控件",
                    "传 window_id（先用 list_windows 取）",
                )
            baseline = self._take_baseline(window_id, verify)
            try:
                res = self._try_semantic(target, action, value, window_id)
            except SayPilotError as e:
                self._discard_baseline(baseline)
                if e.code in (ErrorCode.AT_EDGE, ErrorCode.VOICE_INTERRUPTED):
                    # 边界是终态结论，降级成滚轮注入只会再撞一次边界。
                    raise
                if quiet:
                    # 安静模式下不做降级：滚轮注入由前台应用接收。
                    # 消息里必须保留原始的语义失败原因，否则调用方会去查前台。
                    raise SayPilotError(
                        e.code,
                        f"{e.message}（语义滚动失败；安静模式不降级为滚轮注入）",
                        f"{e.hint}；若确认要改用滚轮注入，传 quiet=false",
                    ) from e
                projected = self._degrade_to_coord(target)
                if projected is None:
                    raise
                target = projected
                degraded_from_ax = True
                degrade_note = (
                    f"UIA {action} 失败（{e.message}），已降级为滚轮注入"
                )
            else:
                self._apply_change(res, window_id, baseline, verify)
                res.elapsed_ms = (time.perf_counter() - started) * 1000
                if res.uncertain:
                    res.detail = (
                        f"{res.detail}；结果不确定，未做任何降级或重试，"
                        "请重新获取树/截图确认当前可见内容"
                    )
                return res

        # 1) 语义动作优先走语义通道（AX / UIA）
        #    注意排除「语义通道侧没有对应实现」的动作：type_text / key_press / activate
        #    只能走坐标/键盘通道。早期版本没排除，调用方对 AX 元素直接打字会在
        #    这里被拦下报「动作 type_text 与通道 ax 不匹配」——但元素本身是 AX
        #    只是动作不是语义动作，报错文本给了完全错误的排查方向。
        if action in SEMANTIC_ACTIONS and target.kind == "ax":
            origin = action  # 降级前的动作名，错误/说明文本必须用它
            # verify 对语义动作同样有效：set_value / press 也会改界面，
            # 而调用方传了 verify=true 却拿到 ``change=None`` 会以为「没变化」，
            # 实际是校验根本没做（早期版本在这里直接 return，静默丢了 verify）。
            baseline = self._take_baseline(window_id, verify)
            res = self._try_semantic(target, action, value, window_id)
            if res.ok:
                self._apply_change(res, window_id, baseline, verify)
                res.elapsed_ms = (time.perf_counter() - started) * 1000
                if res.uncertain:
                    # 动作已发出但没拿到回执：**不降级**。
                    # 走到降级就是把 press 补成一次真实点击，对一个可能已经提交成功的
                    # 按钮再点一次——重复下单、重复发送都是这么发生的。
                    # 这里如实返回「可能已生效」，让调用方重新观察后再决定。
                    audit.record(
                        "uncertain",
                        element_id=res.element_id,
                        action=res.action,
                        channel=res.channel,
                        detail=res.detail,
                    )
                    res.detail = (
                        f"{res.detail}；结果不确定，未做任何降级或重试，"
                        "请重新获取树/截图确认当前状态后再决定"
                    )
                return res
            # AX 失败 → 投影成坐标目标降级
            self._discard_baseline(baseline)
            baseline = None
            target = self._degrade_to_coord(target)
            if target is None:
                raise SayPilotError(
                    ErrorCode.ACTION_UNSUPPORTED,
                    f"AX 动作 {origin} 失败，且元素无可用边界无法降级",
                    "检查元素是否可见，或重新获取树",
                )
            # 语义动作在坐标通道没有对应实现，必须投影成等价的原语动作：
            # press → click（点中心），focus → activate（AXRaise，不产生输入事件）
            if action not in COORD_FALLBACK:
                raise SayPilotError(
                    ErrorCode.ACTION_UNSUPPORTED,
                    f"AX 动作 {origin} 失败，且该动作在坐标通道没有等价实现",
                    "set_value 请改用 type_text；increment/decrement 请改用 key_press",
                )
            fallback = COORD_FALLBACK[origin]
            # 1b) 降级落点同样要过安静模式闸门，且**必须在换掉动作名之前**判定。
            #     两个理由：
            #     - 正确性：press 的 AX 实现失败后会用 click 顶上，而 click 要前台。
            #       不拦就会让「本该安静的语义动作」静默变成一次鼠标注入——
            #       闸门拦的是 action 变量，改名之后再拦就永远拦不住了。
            #     - 可诊断：消息必须说「动作 press」，否则调用方收到
            #       「动作 click 需要前台」，会怀疑自己是不是误发了 click。
            if quiet and self._needs_foreground(fallback, window_id):
                raise self._not_quiet_error(fallback, window_id, via=origin)
            action = fallback
            degraded_from_ax = True
            degrade_note = (
                f"AX {origin} 失败，已降级为 {fallback}（元素 {target.element_id}）"
            )

        # 1a) AX 元素 + 只能在坐标/键盘通道实现的动作：投影成坐标目标后继续。
        #     这类动作在 AX 侧没有对应实现，也不是「降级失败」，不该报错。
        if target.kind == "ax" and action in _PROJECT_TO_COORD:
            projected = self._degrade_to_coord(target)
            if projected is None:
                raise SayPilotError(
                    ErrorCode.ACTION_UNSUPPORTED,
                    f"动作 {action} 需要窗口坐标校验，但元素 {target.element_id} 无可用边界",
                    "文本类元素通常有边界；若确实缺失，请先 focus 该元素再重试",
                )
            target = projected
            # 这不是降级：动作本来就走坐标/键盘通道，不标记 degraded。
            degraded_from_ax = False

        # 2) 安静模式闸门：判断「这次动作会不会改变当前前台窗口」。
        #    必须在执行前判定——执行后再看前台就已经打扰过用户了。
        self._assert_quiet(action, window_id, quiet)

        # 3) 坐标通道
        if target.kind == "coord":
            try:
                res = self._coord(
                    target, pid, window_id, action, value, allow_risky, started, verify, quiet
                )
            except SayPilotError as e:
                # 降级链路上的失败必须带上「原本想做的是哪个动作」。
                # 否则用户对一个 AX 元素发 focus，收到的是「元素 e3 无法通过
                # AXRaise/AXFocused 置前」——他会去查自己是不是误发了 activate，
                # 而真正的原因是 focus 的 AX 实现被拒绝。只补降级信息，
                # 不覆盖原错误码：NOT_QUIET_CAPABLE 仍要让调用方看到。
                if degrade_note:
                    raise SayPilotError(
                        e.code, f"{e.message}（{degrade_note}）", e.hint
                    ) from e
                raise
            # 降级标记必须打在最终结果上：坐标层返回的是全新 ActionResult，
            # 之前打在 AX 中间结果上的 degraded 到这里就丢了。
            res.degraded = degraded_from_ax
            if degrade_note:
                res.detail = f"{degrade_note}；{res.detail}" if res.detail else degrade_note
            return res

        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            f"动作 {action} 与通道 {target.channel} 不匹配",
        )

    # ------------------------------------------------------------------

    def _try_semantic(
        self, target: Target, action: str, value: str | None, window_id: int | None
    ) -> ActionResult:
        """按通道分派语义动作。

        AX 与 UIA 是两套完全不同的 IPC：AX 拿 ``AXUIElement`` 引用直接发消息，
        UIA 每回都要重新起一个 PowerShell 桥接进程、用 AutomationId 重新定位。
        两者返回值形状一致（都是 ``ActionResult``），所以分叉只在这一层，
        上面的降级链、闸门、审计全不用改。
        """
        barge_in.check()
        if target.channel == "uia":
            if window_id is None:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE,
                    f"UIA 动作 {action} 需要 window_id 才能定位控件",
                    "传 window_id（先用 list_windows 取）或重新 get_ui_tree 以重新绑定作用域",
                )
            from .uia import actions as uia_actions

            return uia_actions.execute(target, action, value, int(window_id))
        return self._try_ax(target, action, value)

    def _try_ax(self, target: Target, action: str, value: str | None) -> ActionResult:
        from .ax import actions as ax_actions

        return ax_actions.execute(target, action, value)

    def _degrade_to_coord(self, target: Target) -> Target | None:
        if target.bounds is None or target.bounds.width <= 0 or target.bounds.height <= 0:
            return None
        return Target(
            kind="coord",
            element_id=target.element_id,
            role=target.role,
            label=target.label,
            bounds=target.bounds,
            channel="vision",
            confidence=0.6,  # 由 AX 边界推导的中心点，置信度低于视觉识别结果
            native=target.native,  # activate 等价实现需要原始 AX 元素
        )

    def _coord(
        self,
        target: Target,
        pid: int,
        window_id: int | None,
        action: str,
        value: str | None,
        allow_risky: bool,
        started: float,
        verify: bool = False,
        quiet: bool = True,
    ) -> ActionResult:
        from .vision import coords

        # 安全校验一：危险语义默认拒绝。
        # 白名单 / 自定义清单都在 RiskyRules 内部判定，这里只取结论。
        hit = risky_reason(target, self.rules)
        if hit is not None and not allow_risky:
            raise SayPilotError(
                ErrorCode.RISKY_BLOCKED,
                f"元素「{target.label}」命中危险语义规则「{hit}」，坐标注入路径默认拒绝",
                "确认无误后传 allow_risky=true；也可在 ~/.config/say-pilot/risky.json 里加 allow 白名单",
            )

        # 不产生坐标注入的键盘动作（键盘模拟 / AXRaise 置焦）不需要坐标校验。
        #
        # 前台要求只对真正「把事件投进系统事件流」的动作成立：activate 是 AXRaise，
        # 纯 IPC，不经过前台应用，拿它要求前台等于把一个不打扰的动作变成打扰。
        #
        # 注意这里**不能**直接 return：早期版本在这里 return，把 verify 悄悄丢了，
        # 调用方传 verify=true 也拿不到 change 字段。真机上正是因此以为「校验无效」。
        if action in _KEY_ACTIONS:
            if window_id is not None and action in _FOREGROUND_ACTIONS:
                self._assert_front(window_id)
            if action == "type_text":
                self._assert_typing_target(target, window_id)
            baseline = self._take_baseline(window_id, verify)
            # 安静模式下不给 activate 留「失败就退化成点击」的后门：
            # 那会让一个纯 IPC 的动作静默变成注入，绕过上面所有闸门。
            barge_in.check()
            res = coords.execute(
                target, action, value, Point(0, 0), allow_click_fallback=not quiet
            )
            self._apply_change(res, window_id, baseline, verify)
            res.elapsed_ms = (time.perf_counter() - started) * 1000
            return res

        # 坐标注入类动作：click / right_click / double_click / middle_click /
        # triple_click / scroll / drag。它们都需要真实坐标，且都属于"往屏幕注入鼠标事件"。
        _POINT_ACTIONS = (
            "click", "right_click", "double_click", "middle_click", "triple_click",
            "scroll", "drag",
        )
        if action not in _POINT_ACTIONS:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"坐标通道不支持动作 {action}",
                "可用的坐标动作：" + " / ".join(_POINT_ACTIONS)
                + " / activate / type_text / key_press",
            )

        if target.bounds is None:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, f"元素 {target.element_id} 没有可用坐标"
            )

        # 安全校验二：注入前实时重新读取窗口边界（防止截图后窗口移位）
        if window_id is None:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "坐标注入必须指定 window_id"
            )
        win = win_mod.get_window(window_id)
        point = target.bounds.center

        # 安全校验二：目标点必须落在窗口内。
        #
        # 这一步必须在显示器校验**之前**。真机实测（文本编辑 TextArea，200 行文档）：
        # 该元素的 AX 边界是整个可滚动文档（y=161 高 2800，窗口只有 388pt），中心点
        # (470, 1561) 既越出窗口也不在任何显示器上。先查显示器会返回
        # 「不在任何显示器上……注意副屏 origin 可能为负值」，把调用方引去查屏幕布局，
        # 而真实原因是「文本区边界覆盖整个文档」。窗口是比显示器更具体的容器：
        # 窗口整体落在某块屏内时，窗口内的点必然也在屏内，所以换序不会漏掉任何
        # 真实的屏幕空隙问题——窗口跨屏时点仍在窗口内，随后那一步会照常拦下。
        if not win.bounds.contains(point, margin=EDGE_MARGIN):
            hint = "窗口可能被移动或缩放，请重新获取树/截图"
            if target.role in (Role.TEXT_AREA, Role.TEXT_FIELD):
                # 文本区的 AX 边界是**整个可滚动文档**（实测文本编辑：y=-156 高 3666，
                # 远超 418pt 的窗口），中心点落在窗口外是常态。这是语义降级不可用，
                # 不是窗口移位，必须给出正确指引，否则调用方会反复重取树。
                hint = (
                    "文本编辑类元素的 AX 边界覆盖整个文档而非可视区，"
                    "点击其中心点必然越界。请改用 focus（可聚焦）或 type_text（剪贴板粘贴），"
                    "它们的坐标会钳制到窗口内"
                )
            raise SayPilotError(
                ErrorCode.OUT_OF_BOUNDS,
                f"目标点 ({point.x:.1f}, {point.y:.1f}) 已偏出窗口 {window_id}",
                hint,
            )

        # 安全校验二之上：目标点必须落在某块真实显示器上。
        # 副屏斜挂时屏幕之间有空隙，落进去的点不会报错但事件会被丢弃。
        from . import screens as screen_mod

        try:
            screen_mod.display_at(point)
        except SayPilotError as e:
            if e.code is not ErrorCode.OUT_OF_BOUNDS:
                # 枚举本身失败（缺 pyobjc、平台不支持）不是「点越界」：
                # 把它改写成 OUT_OF_BOUNDS 会把一个环境问题伪装成坐标错误，
                # 调用方会去重取窗口、挪坐标点，而真正缺的是显示器枚举能力。
                raise SayPilotError(
                    e.code,
                    f"无法校验目标点 ({point.x:.1f}, {point.y:.1f}) 是否在显示器上：{e.message}",
                    e.hint or "确认当前平台可枚举显示器",
                ) from e
            raise SayPilotError(
                ErrorCode.OUT_OF_BOUNDS,
                f"目标点 ({point.x:.1f}, {point.y:.1f}) 不在任何显示器上：{e.message}",
                e.hint or "重新枚举窗口与显示器，确认目标窗口没有被拖到屏幕间的空隙里",
            ) from e

        # 安全校验三：目标窗口必须是前台窗口
        self._assert_front(window_id)

        # drag 的终点也必须过同样的边界与屏幕校验：只校验起点的话，
        # 一次「从窗口内拖到屏外空隙」的拖拽会静默丢掉后半段轨迹，
        # 结果是元素被拖到半路就松开，而且不报错。
        if action == "drag":
            end = coords.parse_drag(value)
            try:
                screen_mod.display_at(end)
            except SayPilotError as e:
                if e.code is not ErrorCode.OUT_OF_BOUNDS:
                    raise SayPilotError(
                        e.code,
                        f"无法校验拖拽终点 ({end.x:.1f}, {end.y:.1f}) 是否在显示器上：{e.message}",
                        e.hint or "确认当前平台可枚举显示器",
                    ) from e
                raise SayPilotError(
                    ErrorCode.OUT_OF_BOUNDS,
                    f"拖拽终点 ({end.x:.1f}, {end.y:.1f}) 不在任何显示器上：{e.message}",
                    "终点必须是全局逻辑坐标，且不能落在屏幕之间的空隙里",
                ) from e
            if not win.bounds.contains(end, margin=EDGE_MARGIN):
                raise SayPilotError(
                    ErrorCode.OUT_OF_BOUNDS,
                    f"拖拽终点 ({end.x:.1f}, {end.y:.1f}) 已偏出窗口 {window_id}",
                    "跨窗口拖拽请传 quiet=false 并确认目标窗口在前台；"
                    "终点应为全局逻辑坐标",
                )

        # 可选的「动作后界面变化」校验。
        # 基准图必须在动作之前拍，否则动完再拍只能得到两张一样的图。
        baseline = self._take_baseline(window_id, verify)
        barge_in.check()
        res = coords.execute(target, action, value, point)
        self._apply_change(res, window_id, baseline, verify)

        res.elapsed_ms = (time.perf_counter() - started) * 1000
        return res

    @staticmethod
    def _assert_typing_target(target: Target, window_id: int | None) -> None:
        """Windows 上给 ``type_text`` 加落点校验。

        ``type_text`` 是全局 Unicode 事件流，落点是**当前焦点控件**而不是
        ``target``：窗口在前台并不能证明焦点就在这个输入框里。同窗口里还有
        另一个输入框、焦点停在按钮上、甚至焦点在别的应用，文本都会打进去，
        而且不会报错——这类事故事后只能看到「输入没生效」。所以在注入前问一次
        UIA「焦点是谁」。

        为什么不覆盖 macOS：那边的 ``type_text`` 是剪贴板粘贴，同样依赖前台与
        焦点，但要读焦点就得再添一条 AX IPC 路径；macOS 侧的语义动作自带焦点
        控制（``focus`` / ``set_value``），先把 Windows 这条最容易写错的路堵上。

        为什么 UIA 不可用时拒绝而不是放行：无法校验等于不知道会写到哪里，
        而写入是单向的（发出去就收不回）。
        """
        from . import platform as plat

        if not plat.WINDOWS or window_id is None:
            return
        from .uia import win as uia_win

        if not plat.can_uia():
            raise SayPilotError(
                ErrorCode.PLATFORM_UNSUPPORTED,
                "Windows 上无法校验键盘输入落点：UIA 通道不可用（找不到 Windows PowerShell 5.1）",
                "改用 set_value 走 ValuePattern 赋值；浏览器页面优先走 CDP；"
                r"确认 %SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe 存在",
            )
        # 只有 UIA 采集来的目标才带定位键；视觉目标（v*）没有，此时只校验
        # 「焦点在窗口内且是可编辑控件」，不再比对具体控件。
        #
        # 定位键顺序必须与 ``uia.actions._automation_id_of`` 一致（AutomationId →
        # Name）：那边用 Name 定位、这边却不比对 Name 时，「控件没有 AutomationId」
        # 会让校验退化成「焦点在窗口内即可」——恰好是同名输入框并存、最该拦下的情形。
        automation_id: str | None = None
        name: str | None = None
        ref = target.native
        if isinstance(ref, dict):
            aid = str(ref.get("automation_id") or "").strip()
            automation_id = aid or None
            if not aid:
                nm = str(ref.get("name") or "").strip()
                name = nm or None
        uia_win.assert_typing_target(int(window_id), automation_id, name)

    # -- 界面变化校验 ------------------------------------------------------

    @staticmethod
    def _take_baseline(window_id: int | None, verify: bool):
        """动作前取基准图。截图失败返回 None（动作照常执行，只是没得比）。"""
        if not verify or window_id is None:
            return None
        from .vision import diff

        return diff.take_before(window_id)

    @staticmethod
    def _apply_change(res: ActionResult, window_id: int | None, baseline, verify: bool) -> None:
        """动作后比对并把结论写进 ``res.change``。

        「没变化」只标注不抛错：动作确实发出去了，抛错会让调用方以为注入失败
        而重试，可能导致重复点击。截图失败（``unknown``）更不能当成「没变化」。
        """
        if not verify or window_id is None:
            return
        from .vision import diff

        d = diff.diff_window(window_id, before=baseline)
        diff.cleanup(baseline)
        res.change = d.to_dict()
        if not d.unknown and not d.changed:
            res.change["suspect"] = "no_visible_change"

    @staticmethod
    def _discard_baseline(baseline) -> None:
        """降级路径放弃本次基准图，避免在 tmp 里留下孤儿截屏。"""
        if baseline is None:
            return
        from .vision import diff

        diff.cleanup(baseline)

    @staticmethod
    def _needs_foreground(action: str, window_id: int | None) -> bool:
        """这个动作是否必须**切换**前台才能执行。

        判据刻意不是「目标窗口是否在前台」，而是「是否需要切换前台」：

        - 不用系统事件流的动作（AX 语义动作 / activate / CDP）→ 永远 False。
        - 用事件流的动作，但目标窗口已经是前台 → 不需要切换 → False。
          **用户此刻正在用那个窗口时，点它不打扰任何人，quiet 不该误伤。**
        - 用事件流的动作且目标在别的应用 → 必须切台 → True。
        - 用事件流的动作但**没有 window_id** → True。
          无法证明「目标就是当前前台」，就不能声称安静。
        """
        if action not in _FOREGROUND_ACTIONS:
            return False  # AX 语义动作 / activate：走 IPC，与前台无关
        if window_id is None:
            # 早期版本这里 return False，把「不知道」当成「不需要」，
            # 结果是 type_text / key_press 在 window_id 缺失时**完全绕过闸门**：
            # 剪贴板内容会被直接粘贴进用户当前正在用的应用（键盘事件不挑坐标，
            # 所以坐标通道的 UNRESOLVABLE 兜不住它）。这不是保守与激进的选择，
            # 而是「不知道就别动」。
            return True
        return not win_mod.is_front_window(window_id)

    @staticmethod
    def _not_quiet_error(
        action: str, window_id: int | None, via: str | None = None
    ) -> SayPilotError:
        """构造 ``NOT_QUIET_CAPABLE``。

        ``via`` 非空表示这是**降级链路上**的拒绝：原始语义动作 ``via`` 的 AX 实现失败，
        它的等价原语 ``action`` 需要前台。消息必须同时提到两者，否则调用方会以为自己
        误发了 ``action``。

        ``window_id`` 为 None 是第三种情况：不是「目标在后台」，而是「无从判断」，
        提示必须给出「补上 window_id」这条路，否则调用方会反复重试同一个参数。
        """
        if window_id is None:
            msg = (
                f"动作 {action} 会把事件投进系统事件流，但没给 window_id，"
                "无法判断目标是否已是前台窗口。安静模式不会在无法确认的情况下注入。"
            )
            hint = (
                "传 window_id（先用 list_windows 取），让本工具确认目标就是当前前台；"
                "或改用 AX 语义动作 / CDP 通道；确实要盲注入时传 quiet=false。"
            )
        elif via is None:
            msg = (
                f"动作 {action} 需要 {window_id} 成为前台窗口才能执行（事件由前台应用接收），"
                "而当前它不在前台。安静模式拒绝切台。"
            )
            hint = (
                "改用语义动作（AX / UIA：press / set_value / focus / increment / "
                "decrement，Windows 上 scroll 走 UIA ScrollPattern）或 CDP 通道"
                "——它们不需要前台。确实需要注入时传 quiet=false。"
            )
        else:
            msg = (
                f"动作 {via} 的 AX 实现失败，其等价降级动作 {action} 需要 {window_id} "
                "成为前台窗口才能执行，而当前它不在前台。安静模式不做这次降级。"
            )
            hint = (
                f"重新获取树并确认元素支持 {via}；或先用 CDP / AX focus 让目标成为"
                "可交互元素；确实需要这一步落成鼠标注入时传 quiet=false。"
            )
        return SayPilotError(ErrorCode.NOT_QUIET_CAPABLE, msg, hint)

    @classmethod
    def _assert_quiet(cls, action: str, window_id: int | None, quiet: bool) -> None:
        """安静模式闸门：执行前判定这个动作会不会改变当前前台窗口。

        必须在执行前判定——执行后再看前台就已经打扰过用户了。

        拒绝而不是「尽力而为」：静默降级成不希望的行为（比如悄悄不点击）会让调用方
        以为操作成功了，后续步骤连锁失败且原因不明。宁可明确报 `NOT_QUIET_CAPABLE`
        让调用方决定是否显式开 `quiet=false`。
        """
        if not quiet:
            return
        if cls._needs_foreground(action, window_id):
            raise cls._not_quiet_error(action, window_id)

    def _assert_front(self, window_id: int) -> None:
        if not REQUIRE_FRONT_FOR_INJECTION:
            return
        if not win_mod.is_front_window(window_id):
            raise SayPilotError(
                ErrorCode.NOT_FRONT_WINDOW,
                f"窗口 {window_id} 不是前台窗口，注入事件可能落到其他应用",
                "先激活目标窗口（用 press 点击其标题栏或调用 activate）",
            )
