"""跨进程语音插话状态：确认插话后先阻止旧任务继续操作桌面。"""

from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Event

from ..plugin_config import config_path
from ..types import ErrorCode, SayPilotError
from ._state import updating, write_atomic

if os.name == "posix":
    import fcntl

DEFAULT_SESSION_KEY = "default"
TTL_SECONDS = 30.0
_KEY_RE = re.compile(r"[^A-Za-z0-9_-]+")
_task: ContextVar[tuple[str, int, Event | None] | None] = ContextVar("voice_task", default=None)


def _session_key(session_key: str | None) -> str:
    key = _KEY_RE.sub("", str(session_key or ""))[:32]
    return key or DEFAULT_SESSION_KEY


def path(session_key: str | None = None) -> Path:
    return config_path().with_name(f"voice-barge-in-{_session_key(session_key)}.json")


def _state(session_key: str | None, now: float | None = None) -> tuple[int, bool]:
    try:
        payload = json.loads(path(session_key).read_text(encoding="utf-8"))
        version = int(payload.get("generation", 0))
        started = float(payload.get("ts") or 0.0)
    except (OSError, TypeError, ValueError, AttributeError):
        return 0, False
    current = time.time() if now is None else float(now)
    return version, bool(payload.get("active") and started > 0 and current - started <= TTL_SECONDS)


def generation(session_key: str | None) -> int:
    return _state(session_key)[0]


def active(session_key: str | None = None, *, now: float | None = None) -> bool:
    return _state(session_key, now)[1]


def arm(session_key: str | None = None, *, ts: float | None = None) -> int:
    target = path(session_key)
    with updating(target):
        version = generation(session_key) + 1
        write_atomic(target, {"active": True, "ts": time.time() if ts is None else ts,
                              "generation": version})
        return version


def release(session_key: str | None = None, *, generation: int | None = None) -> bool:
    """只允许当前插话解除暂停，保留代号使已取消的批次无法复活。"""
    target = path(session_key)
    if not target.exists():
        return generation in (0, None)
    try:
        with updating(target):
            version, paused = _state(session_key)
            if generation is not None and generation != version:
                return False
            if paused:
                write_atomic(target, {"active": False, "generation": version})
            return True
    except OSError:
        # 保留原暂停直到超时，不能因文件写入失败跳过监听器的退出清理。
        return False


def register_listener(session_key: str | None) -> None:
    target = path(session_key).with_suffix(".tasks")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch(mode=0o600, exist_ok=True)


def busy(session_key: str | None) -> bool:
    """任务持有共享锁，进程退出会自动释放，避免留下永久忙碌标记。"""
    if os.name != "posix":
        return False
    try:
        with path(session_key).with_suffix(".tasks").open("r") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    return False


@contextmanager
def task(session_key: str | None, *, expected: int | None = None, stop_event: Event | None = None):
    key = _session_key(session_key)
    parent = _task.get()
    if parent and parent[0] == key:
        yield
        return
    version, paused = _state(key)
    guard = None
    if os.name == "posix":
        try:
            guard = path(key).with_suffix(".tasks").open("r")
            fcntl.flock(guard, fcntl.LOCK_SH)
        except OSError:
            if guard:
                guard.close()
            guard = None
    initial = version if expected is None else expected
    handle = _task.set((key, -1 if paused else initial, stop_event))
    try:
        yield
    finally:
        _task.reset(handle)
        if guard:
            guard.close()


def cancelled() -> bool:
    current = _task.get()
    if current is None:
        return False
    if current[2] is not None and current[2].is_set():
        return True
    version, paused = _state(current[0])
    return paused or current[1] != version


def check() -> None:
    if cancelled():
        raise SayPilotError(
            ErrorCode.VOICE_INTERRUPTED, "用户已经开口插话，旧任务已停止",
            "不要继续旧计划或重试刚才的动作，收到新的用户消息后再重新规划",
        )


__all__ = ["DEFAULT_SESSION_KEY", "TTL_SECONDS", "active", "arm", "busy", "cancelled",
           "check", "generation", "path", "register_listener", "release", "task"]
