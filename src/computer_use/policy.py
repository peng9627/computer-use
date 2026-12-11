"""危险动作清单：来源、加载与匹配。

设计问题（DESIGN 14 节）：清单由谁定义——静态语义表还是首次运行学习？
结论：**静态表为基线，用户配置为增量**，不做学习。

* 学习会引入不可解释的行为漂移：同一段自动化脚本今天放行、明天被拦，
  且拦截理由无法审计。
* 静态表可评审、可 diff、可进代码评审流程；用户配置挂在外部 JSON 上，
  不同项目可以带自己的清单。

匹配规则（按优先级）：

1. 精确词（``word``）——按**词边界**匹配，避免 ``send`` 命中 ``sender``。
   中文没有词边界，中文词一律按子串匹配。
2. 正则（``pattern``）——给需要复杂语义的场合，编译失败要立即报错而不是静默失效。
3. 白名单（``allow``）——先于全部规则判定。用于「搜索框里有『删除订单』按钮，
   但这次要点的其实是文本框」这类明知故犯的场景，比 ``allow_risky`` 精确得多。

配置文件位置（后者覆盖前者的同名字段，列表则合并）：

1. 包内置默认表（本文件 ``DEFAULT_RULES``，不可关闭，防止被静默清空）
2. ``$COMPUTER_USE_HOME/config/risky.json``（macOS 为 ``~/Library/Application Support/computer-use/config/risky.json``）
3. ``$COMPUTER_USE_RISKY_FILE`` 指向的文件
4. 构造时显式传入的 dict（单测与调用方直接注入）
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .paths import home
from .types import ComputerUseError, ErrorCode


#: 内置基线。分两段：英文走词边界，中文走子串。
#: 收录标准：**误触代价高且不可撤销**的动作。纯导航/查询一律不进表。
DEFAULT_RULES: dict = {
    "words": [
        # 破坏性
        "delete", "remove", "trash", "erase", "reset", "wipe", "clear",
        "discard", "overwrite", "uninstall",
        # 提交/支付
        "submit", "confirm", "send", "pay", "buy", "purchase", "checkout",
        "transfer", "withdraw",
        # 权限/账户
        "revoke", "disable", "logout", "signout", "unlink", "unsubscribe",
        # 中文
        "删除", "移除", "清空", "重置", "废弃", "覆盖",
        "提交", "确认", "支付", "付款", "购买", "支付订单", "转账", "提现",
        "注销", "解绑", "退订", "撤销授权",
    ],
    "patterns": [
        # 形如「删除全部」「Delete All」这类批量破坏
        r"\bdelete\s+(all|everything)\b",
        r"删除(全部|所有)",
    ],
    "allow": [],
}


def config_dir() -> Path:
    """用户配置文件目录。

    macOS/Linux 保留 ``~/.config``（XDG 惯例，用户已有的文件不能失效）；
    Windows 上 ``~/.config`` 不是任何工具的惯例，改用 ``%APPDATA%`` 下的产品目录。
    """
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base) / "computer-use"
        return home() / "config"
    return Path.home() / ".config" / "computer-use"


def _default_config_paths() -> list[Path]:
    p = [config_dir() / "risky.json"]
    env = os.environ.get("COMPUTER_USE_RISKY_FILE")
    if env:
        p.append(Path(env))
    return p


@dataclass
class RiskyRules:
    words: list[str] = field(default_factory=list)
    patterns: list[re.Pattern] = field(default_factory=list)
    allow: list[str] = field(default_factory=list)
    #: 记录来源，便于报错时说清"这条规则哪来的"
    sources: list[str] = field(default_factory=list)

    # -- 匹配 --------------------------------------------------------------

    def match(self, text: str) -> str | None:
        """返回命中的规则原文；未命中返回 None。"""
        t = (text or "").strip()
        if not t:
            return None
        low = t.lower()

        # 白名单优先：用户明确说「这个不要拦」
        for a in self.allow:
            if a.lower() in low:
                return None

        for p in self.patterns:
            if p.search(low):
                return p.pattern

        for w in self.words:
            wl = w.lower()
            if _is_cjk(wl):
                if wl in low:
                    return w
            elif re.search(rf"(?<![a-z0-9]){re.escape(wl)}(?![a-z0-9])", low):
                return w
        return None

    def to_dict(self) -> dict:
        return {
            "words": len(self.words),
            "patterns": [p.pattern for p in self.patterns],
            "allow": list(self.allow),
            "sources": list(self.sources),
        }


def _is_cjk(s: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in s)


def _compile(patterns: list[str]) -> list[re.Pattern]:
    out = []
    for pat in patterns:
        try:
            out.append(re.compile(pat, re.IGNORECASE))
        except re.error as e:
            raise ComputerUseError(
                ErrorCode.INTERNAL,
                f"危险动作清单里的正则非法：「{pat}」",
                f"re 报错：{e}",
            ) from e
    return out


def _merge(base: dict, extra: dict) -> dict:
    out = {
        "words": list(base.get("words") or []),
        "patterns": list(base.get("patterns") or []),
        "allow": list(base.get("allow") or []),
    }
    for key in ("words", "patterns", "allow"):
        for v in extra.get(key) or []:
            if v not in out[key]:
                out[key].append(v)
    return out


def load_rules(
    explicit: dict | None = None,
    paths: list[Path] | None = None,
    include_defaults: bool = True,
) -> RiskyRules:
    """按「内置 → 用户配置 → 环境变量 → 显式传入」的顺序合并。

    文件不存在不报错（用户可能没配）；文件存在但 JSON 非法要报错，
    否则配置写错了会静默退化成"只有内置表"，属于最危险的失败模式。
    """
    data = dict(DEFAULT_RULES) if include_defaults else {"words": [], "patterns": [], "allow": []}
    sources: list[str] = ["builtin"] if include_defaults else []

    for p in (paths if paths is not None else _default_config_paths()):
        if not p.exists():
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ComputerUseError(
                ErrorCode.INTERNAL,
                f"危险动作清单 {p} 不是合法 JSON",
                f"第 {e.lineno} 行第 {e.colno} 列：{e.msg}",
            ) from e
        if not isinstance(raw, dict):
            raise ComputerUseError(
                ErrorCode.INTERNAL, f"危险动作清单 {p} 顶层必须是对象", '形如 {"words": [...], "allow": [...]}'
            )
        data = _merge(data, raw)
        sources.append(str(p))

    if explicit:
        data = _merge(data, explicit)
        sources.append("explicit")

    return RiskyRules(
        words=data["words"],
        patterns=_compile(data["patterns"]),
        allow=data["allow"],
        sources=sources,
    )
