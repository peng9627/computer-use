"""当前 MCP 会话的标识：按调用方 thread 隔离多个 agent 会话的语音状态。

Codex 在每次 ``tools/call`` 的 ``_meta`` 里带上 ``threadId`` / ``sessionId``；
中间件把它写进 contextvar，工具函数据此派生稳定的 session key。拿不到 thread 时
退回环境变量或进程级随机 key（保持旧行为，仅用于不提供 meta 的宿主）。
"""

from __future__ import annotations

import contextvars
import hashlib
import os
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_SESSION_KEY = uuid.uuid4().hex[:8]
_KEY_RE = re.compile(r"[^A-Za-z0-9_-]+")
_THREAD_RE = re.compile(r"[^A-Za-z0-9._:-]+")
_current_thread: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "computer_use_voice_thread", default=None,
)


def clean_thread_id(value: Any) -> str | None:
    """规范化调用方传入的 thread id；非法值一律视为没有。"""
    if not isinstance(value, str):
        return None
    cleaned = _THREAD_RE.sub("", value.strip())[:128]
    return cleaned or None


def extract_thread_id(meta: Mapping[str, Any] | None) -> str | None:
    """从 MCP 请求 ``_meta`` 里取调用方会话：优先 threadId，其次 sessionId。"""
    if not isinstance(meta, Mapping):
        return None
    for name in ("threadId", "thread_id", "sessionId", "session_id"):
        found = clean_thread_id(meta.get(name))
        if found:
            return found
    return None


def session_key_for(thread_id: str) -> str:
    """由 thread id 派生稳定的会话 key：同一 thread 跨进程重启保持一致。"""
    return hashlib.sha256(str(thread_id).encode("utf-8")).hexdigest()[:8]


def current_thread_id() -> str | None:
    """当前 tools/call 请求携带的调用方 thread id（无请求上下文时为 None）。"""
    return _current_thread.get()


def set_current_thread_id(thread_id: str | None) -> contextvars.Token[str | None]:
    return _current_thread.set(clean_thread_id(thread_id))


def reset_current_thread_id(token: contextvars.Token[str | None]) -> None:
    _current_thread.reset(token)


def session_key() -> str:
    """返回当前 MCP server 进程的会话 key，可通过环境变量覆盖（测试/调试用）。"""
    override = _KEY_RE.sub("", os.environ.get("COMPUTER_USE_SESSION_KEY", "").strip())[:32]
    if override:
        return override
    for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        value = os.environ.get(name, "").strip()
        if value:
            return session_key_for(value)
    return _SESSION_KEY


def session_label() -> str:
    """返回窗口上展示的项目名；默认取当前工作目录名。"""
    override = os.environ.get("COMPUTER_USE_SESSION_LABEL", "").strip()
    if override:
        return override[:60]
    cwd = Path.cwd()
    return cwd.name or str(cwd)


__all__ = [
    "clean_thread_id",
    "current_thread_id",
    "extract_thread_id",
    "reset_current_thread_id",
    "session_key",
    "session_key_for",
    "session_label",
    "set_current_thread_id",
]
