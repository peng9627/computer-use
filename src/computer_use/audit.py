"""动作审计日志：每条对界面的写操作落一行 JSONL。

为什么必须有：`act` 会点按钮、填表单、发快捷键。一旦出现「谁把订单提交了」
这类问题，没有持久记录就只能靠猜。桌面上没有 shell history 这种东西——
注入的 CGEvent 不留任何痕迹。

三条设计约束：

1. **记账不能影响动作**。审计写入任何异常都必须被吞掉：日志目录只读、磁盘满、
   编码错误，都不能让一次本来成功的点击变成失败。
2. **先审计后执行，结果补记**。被安全闸门拒绝的动作（危险语义、非前台、安静模式）
   同样要留痕——「尝试过但被拦下」在合规审计里和「执行成功」同等重要。
   因此写入分两步：``attempt()`` 在分发前，``finish()`` 带结果。
3. **有上限**。JSONL 只追加，长期运行会无限增长。按大小轮转，
   保留一份历史文件，够追溯即可，不做归档压缩。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from . import paths

#: 审计文件默认位置。与截图缓存同目录，便于一起打包取证。
#: 每次调用重新解析：环境变量 ``COMPUTER_USE_HOME`` 对测试与多实例隔离生效。
_DEFAULT_PATH_NAME = "audit.jsonl"

#: 单个文件上限（字节）。超过就轮转成 ``audit.jsonl.1``（覆盖旧的历史）。
MAX_BYTES = 8 * 1024 * 1024

#: 环境变量覆盖，便于测试与多实例隔离。
ENV_PATH = "COMPUTER_USE_AUDIT_FILE"

#: 设为 ``1`` 可彻底关闭审计（仅用于性能敏感的实验）。
ENV_DISABLE = "COMPUTER_USE_AUDIT_OFF"

#: 这些动作的 ``value`` 是**用户内容**（密码、消息正文），不得进审计日志。
#: 审计要记「做了什么、对哪个元素」，不需要记「输入了什么」。
#: 放在这里而不是 dispatcher：CDP 与 dispatcher 两条路径都要用同一份名单，
#: 分散定义迟早会有一条通道被漏掉。
SECRET_ACTIONS: frozenset[str] = frozenset({"set_value", "type_text"})


def redact(action: str | None, value: str | None) -> str | None:
    """把携带用户内容的 ``value`` 换成占位符。其它动作原样返回。"""
    if str(action) in SECRET_ACTIONS:
        return "<redacted>"
    return value


def _disabled() -> bool:
    return os.environ.get(ENV_DISABLE) == "1"


def audit_path() -> Path:
    custom = os.environ.get(ENV_PATH)
    if custom:
        return Path(custom).expanduser()
    return paths.home() / _DEFAULT_PATH_NAME


def _rotate(path: Path) -> None:
    """超过上限就换成 ``.1``。只保留一代历史，不做压缩归档。"""
    try:
        if path.exists() and path.stat().st_size > MAX_BYTES:
            backup = path.with_suffix(path.suffix + ".1")
            # 覆盖式轮转：旧的历史在合规场景里价值低于「磁盘不被吃满」
            os.replace(path, backup)
    except OSError:
        pass


def record(event: str, **fields: Any) -> None:
    """写一行审计记录。**绝不抛异常**。

    ``event`` 取 ``"attempt"`` / ``"done"`` / ``"blocked"`` / ``"degraded"``。
    其余字段原样落盘，不做 schema 校验——审计的价值在于「当时到底发生了什么」，
    为了格式统一而丢掉异常信息是本末倒置。
    """
    if _disabled():
        return
    path = audit_path()
    line = {"ts": round(time.time(), 3), "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event}
    line.update(fields)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate(path)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    except Exception:
        # 记账失败不能影响真实动作
        pass


def tail(n: int = 20) -> list[dict]:
    """读最近 ``n`` 条记录，供诊断用。读不到就返回空列表。"""
    path = audit_path()
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for raw in lines[-n:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out
