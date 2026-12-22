"""本地快命令：少量固定句式在模型之前匹配，命中后直接走现有执行链。

设计参考 freefall（MIT）的 instant grammar 与 opensky（MIT）的本地命令短路：
简单请求不该为了「滚动一屏」「按个快捷键」等一次网络模型往返。这里只做
**意图解析**——不产生任何副作用，也不绕过安全闸门；执行由 quick 层交给
Dispatcher，危险语义清单、前台校验、落点校验与审计全部照旧。

只有能确定含义的整句才匹配（整句锚定）。多步任务（「打开设置然后关掉深色模式」）
一律返回 None 交给模型，猜错一句的代价远高于多一次调用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Platform = Literal["mac", "win"]


@dataclass(frozen=True)
class Intent:
    """一个本地可执行的意图。value 即传给 dispatcher 的 action 参数。"""

    kind: Literal["scroll", "key", "type", "click", "repeat"]
    action: str
    value: str | None = None
    label: str = ""
    browser_only: bool = False
    amount: float = 1.0  # repeat 用：1.0 原量，0.5 减半
    note: str = ""


_PUNCT = " \t\r\n。！？!?，,.;；、：:…~～"
_PREFIX = re.compile(
    r"^(?:please\s+|hey\s+computer[,\s]*|computer[,\s]*|okay[,\s]*|ok[,\s]*"
    r"|请(?:你)?\s*|麻烦(?:你)?\s*|请帮我\s*|帮我\s*|小c[,，]?\s*|你好小c[,，]?\s*)"
)


def normalize(text: str) -> str:
    """小写、去首尾标点、合并空白，并剥掉称呼/礼貌前缀。"""
    t = re.sub(r"\s+", " ", text.strip().lower()).strip(_PUNCT)
    for _ in range(3):
        m = _PREFIX.match(t)
        if not m:
            break
        t = t[m.end():].strip(_PUNCT)
    return t


# ---------------------------------------------------------------------------
# 滚动
# ---------------------------------------------------------------------------

#: 「一格」在现有 dispatcher 里就是 scroll 的 1 个单位；语音里默认 3 个。
_DEFAULT_SCROLL = 3
_PAGE_SCROLL = 10
_MAX_SCROLL = 50
_SCROLL_WORDS = {
    "a little": 1, "a bit": 1, "一点": 1,
    "more": 6, "a lot": 6, "多一点": 6,
    "a page": _PAGE_SCROLL, "one page": _PAGE_SCROLL, "一页": _PAGE_SCROLL,
    "half a page": _PAGE_SCROLL // 2, "半页": _PAGE_SCROLL // 2,
}

_SCROLL_EN = re.compile(
    r"^(?:scroll|page)\s+(?P<dir>up|down)"
    r"(?:\s+(?:by\s+)?(?P<amount>\d{1,3}|a little|a bit|a lot|more|a page|one page|half a page)"
    r"(?:\s+(?:times|notches|steps|lines))?)?$"
)
_SCROLL_ZH = re.compile(
    r"^(?P<dir>向上|向下|往上|往下|上|下)\s*(?:滚动|滚|滑动|滑)?"
    r"(?:\s*(?P<amount>\d{1,3}|一|二|两|三|四|五|六|七|八|九|十|半)?\s*(?:行|下|次|格))?$"
)
_ZH_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
           "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _clamp(n: int) -> int:
    return max(1, min(_MAX_SCROLL, n))


def _scroll_value(direction: str, n: int) -> str:
    return f"{'down' if direction == 'down' else 'up'}:{_clamp(n)}"


def _parse_scroll(t: str, label: str) -> Intent | None:
    m = _SCROLL_EN.fullmatch(t)
    if m:
        raw = m.group("amount")
        n = _DEFAULT_SCROLL if raw is None else (
            int(raw) if raw.isdigit() else _SCROLL_WORDS.get(raw, _DEFAULT_SCROLL)
        )
        return Intent("scroll", "scroll", _scroll_value(m.group("dir"), n), label,
                      note=f"scroll {m.group('dir')} x{n}")

    m = _SCROLL_ZH.fullmatch(t)
    if m:
        direction = "down" if m.group("dir") in ("向下", "往下", "下") else "up"
        raw = m.group("amount")
        if raw is None or raw == "":
            n = _DEFAULT_SCROLL if "滚" in t or "滑" in t else _DEFAULT_SCROLL
        elif raw.isdigit():
            n = int(raw)
        elif raw == "半":
            n = _PAGE_SCROLL // 2
        else:
            n = _ZH_NUM.get(raw, _DEFAULT_SCROLL)
        return Intent("scroll", "scroll", _scroll_value(direction, n), label,
                      note=f"scroll {direction} x{n}")

    if t in ("滚到底", "滚到底部", "scroll to bottom", "scroll to the bottom"):
        return Intent("scroll", "scroll", _scroll_value("down", 20), label, note="scroll to bottom")
    if t in ("滚到顶", "滚到顶部", "scroll to top", "scroll to the top"):
        return Intent("scroll", "scroll", _scroll_value("up", 20), label, note="scroll to top")
    if t in ("下一页", "page down", "next page"):
        return Intent("scroll", "scroll", _scroll_value("down", _PAGE_SCROLL), label, note="page down")
    if t in ("上一页", "page up", "previous page"):
        return Intent("scroll", "scroll", _scroll_value("up", _PAGE_SCROLL), label, note="page up")
    return None


# ---------------------------------------------------------------------------
# 点击（当前指针位置）与重复上一次滚动
# ---------------------------------------------------------------------------

_CLICKS: dict[str, str] = {
    "click": "click", "click here": "click", "click that": "click",
    "点击": "click", "点一下": "click", "点这里": "click",
    "double click": "double_click", "double-click": "double_click", "双击": "double_click",
    "right click": "right_click", "right-click": "right_click",
    "右键": "right_click", "右键点击": "right_click", "右击": "right_click",
}

_REPEAT = frozenset({
    "again", "do that again", "repeat", "repeat that", "same again",
    "再来一次", "再来", "再滚一次", "重复",
})
_MORE = frozenset({
    "a little more", "a bit more", "more", "多一点", "再来一点", "再滚一点",
})


# ---------------------------------------------------------------------------
# 快捷键
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Shortcut:
    phrases: tuple[str, ...]
    mac: str
    win: str
    browser_only: bool = False


_SHORTCUTS: tuple[_Shortcut, ...] = (
    _Shortcut(("find", "find on page", "find in page", "open find", "find bar",
               "查找", "页内查找", "查找页面", "搜索本页", "在本页查找"),
              "cmd+f", "ctrl+f", browser_only=True),
    _Shortcut(("go back", "back", "go back a page", "后退", "返回", "回上一页"),
              "cmd+[", "alt+left", browser_only=True),
    _Shortcut(("go forward", "forward", "进入下一页", "前进"),
              "cmd+]", "alt+right", browser_only=True),
    _Shortcut(("reload", "refresh", "reload page", "refresh page",
               "刷新", "刷新页面", "重新加载"),
              "cmd+r", "ctrl+r", browser_only=True),
    _Shortcut(("new tab", "open a new tab", "open new tab",
               "新建标签页", "新标签页", "打开新标签页"),
              "cmd+t", "ctrl+t", browser_only=True),
    _Shortcut(("close tab", "close this tab", "关闭标签页", "关掉这个标签页"),
              "cmd+w", "ctrl+w", browser_only=True),
    _Shortcut(("undo", "undo that", "撤销", "撤销一下"), "cmd+z", "ctrl+z"),
    _Shortcut(("copy", "复制"), "cmd+c", "ctrl+c"),
    _Shortcut(("paste", "粘贴"), "cmd+v", "ctrl+v"),
    _Shortcut(("cut", "剪切"), "cmd+x", "ctrl+x"),
    _Shortcut(("select all", "全选"), "cmd+a", "ctrl+a"),
    _Shortcut(("zoom in", "放大"), "cmd+=", "ctrl+="),
    _Shortcut(("zoom out", "缩小"), "cmd+-", "ctrl+-"),
)

_SHORTCUT_INDEX: dict[str, _Shortcut] = {
    phrase: sc for sc in _SHORTCUTS for phrase in sc.phrases
}


# ---------------------------------------------------------------------------
# 组合键与键入
# ---------------------------------------------------------------------------

_MODS_MAC = {"cmd", "command", "ctrl", "control", "alt", "option", "opt", "shift", "fn"}
_MODS_WIN = {"ctrl", "control", "alt", "shift", "win"}
_NAMED_KEYS = {
    "return", "enter", "tab", "space", "escape", "esc", "backspace", "delete", "del",
    "left", "right", "up", "down", "home", "end", "pageup", "pagedown", "insert",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
}
_ZH_KEYS = {
    "回车": "enter", "空格": "space", "制表": "tab", "退格": "backspace", "删除": "delete",
    "退出": "escape", "上页": "pageup", "下页": "pagedown",
    "上": "up", "下": "down", "左": "left", "右": "right",
}
_ZH_MODS = {"命令": "cmd", "控制": "ctrl", "选项": "alt", "换档": "shift", "窗口": "win"}

_PRESS = re.compile(r"^(?:press|hit|按下|按|敲)\s*(?P<combo>.+)$")


def _normalize_chord(expr: str, platform: Platform) -> str | None:
    expr = expr.strip()
    for zh, en in _ZH_KEYS.items():
        expr = expr.replace(zh, en)
    for zh, en in _ZH_MODS.items():
        expr = expr.replace(zh, en)
    parts = [p for p in re.split(r"[\s+]+", expr.lower()) if p]
    if not parts or len(parts) > 5:
        return None
    mods = _MODS_MAC if platform == "mac" else _MODS_WIN
    keys: list[str] = []
    for p in parts:
        if p in mods:
            keys.append(p)
        elif p in _NAMED_KEYS or (len(p) == 1 and p.isprintable()):
            keys.append(p)
        else:
            return None
    return "+".join(keys)


_TYPE_EN = re.compile(r"^(?:type|write)\s+(?P<text>.+)$")
_TYPE_ZH = re.compile(r"^(?:输入|键入|打字)\s*[:：]?\s*(?P<text>.+)$")
_QUOTED = re.compile(r"^(?:\"(?P<a>.+)\"|「(?P<b>.+)」|'(?P<c>.+)')$")
#: 句子里出现这些连接词，多半是「让模型去完成一件事」，不是字面键入。
_TASKY_EN = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b"
)
_TASKY_ZH = re.compile(r"(然后|并且|并|把|给|发送|发到|告诉|回复|打开)")


def _parse_type(t: str, label: str) -> Intent | None:
    m = _TYPE_EN.fullmatch(t) or _TYPE_ZH.fullmatch(t)
    if not m:
        return None
    text = m.group("text").strip()
    quoted = _QUOTED.fullmatch(text)
    if quoted:
        text = quoted.group("a") or quoted.group("b") or quoted.group("c") or ""
    elif _TASKY_EN.search(text) or _TASKY_ZH.search(text):
        return None
    if not text or len(text) > 500:
        return None
    return Intent("type", "type_text", text, label, note="type text")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def parse_command(text: str, *, platform: Platform, browser: bool = False) -> Intent | None:
    """把一句话解析成本地意图；匹配不上返回 None（交给模型）。

    ``browser=True`` 只影响 browser_only 的快捷键：不在已知浏览器里时，
    cmd+r（Xcode 里是 Run）/cmd+[ 等含义不同，必须交回模型判断。
    """
    raw = text.strip()
    t = normalize(raw)
    if not t:
        return None

    if t in _REPEAT:
        return Intent("repeat", "scroll", None, raw, amount=1.0, note="repeat last scroll")
    if t in _MORE:
        return Intent("repeat", "scroll", None, raw, amount=0.5, note="half of last scroll")

    hit = _SHORTCUT_INDEX.get(t)
    if hit is not None:
        sc = hit
        if sc.browser_only and not browser:
            return None
        chord = sc.mac if platform == "mac" else sc.win
        return Intent("key", "key_press", chord, raw, browser_only=sc.browser_only,
                      note=f"shortcut {chord}")

    scrolled = _parse_scroll(t, raw)
    if scrolled is not None:
        return scrolled

    action = _CLICKS.get(t)
    if action is not None:
        return Intent("click", action, None, raw, note=f"{action} at pointer")

    m = _PRESS.fullmatch(t)
    if m:
        chord = _normalize_chord(m.group("combo"), platform)
        if chord is not None:
            return Intent("key", "key_press", chord, raw, note=f"key {chord}")
        return None

    return _parse_type(t, raw)


__all__ = ["Intent", "Platform", "normalize", "parse_command"]
