"""当前 MCP 会话的标识：同一进程内稳定，用来隔离多个 agent 会话的语音状态。"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from pathlib import Path

_SESSION_KEY = uuid.uuid4().hex[:8]
_KEY_RE = re.compile(r"[^A-Za-z0-9_-]+")


def session_key() -> str:
    """返回当前 MCP server 进程的会话 key，可通过环境变量覆盖（测试/调试用）。"""
    override = _KEY_RE.sub("", os.environ.get("COMPUTER_USE_SESSION_KEY", "").strip())[:32]
    if override:
        return override
    for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        value = os.environ.get(name, "").strip()
        if value:
            return hashlib.sha256(value.encode("utf-8")).hexdigest()[:8]
    return _SESSION_KEY


def session_label() -> str:
    """返回窗口上展示的项目名；默认取当前工作目录名。"""
    override = os.environ.get("COMPUTER_USE_SESSION_LABEL", "").strip()
    if override:
        return override[:60]
    cwd = Path.cwd()
    return cwd.name or str(cwd)


__all__ = ["session_key", "session_label"]
