"""各次朗读独立记录回声窗口，按会话或全局打断，普通录音避开所有外放。"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..plugin_config import config_path
from ._state import updating, write_atomic

_SPEAK_FILENAME = "voice-speaking.json"
_INTERRUPT_FILENAME = "voice-interrupt.json"
TAIL_SECONDS = 0.4
MAX_SPEAK_SECONDS = 65.0


def speaking_path() -> Path:
    return config_path().with_name(_SPEAK_FILENAME)


def interrupt_path() -> Path:
    return config_path().with_name(_INTERRUPT_FILENAME)


def _read_payload(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _active(payload: dict, now: float) -> bool:
    if not isinstance(payload, dict):
        return False
    try:
        until = float(payload.get("until") or 0.0)
        pid = int(payload.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if until <= now:
        return False
    if pid and not _pid_alive(pid):
        return False
    return True


def _windows(now: float | None = None) -> dict:
    current = time.time() if now is None else now
    data = _read_payload(speaking_path())
    windows = data.get("windows")
    if not isinstance(windows, dict):
        windows = {"legacy": data} if data else {}
    return {key: item for key, item in windows.items() if _active(item, current)}


def is_speaking(now: float | None = None) -> bool:
    return bool(_windows(now))


def speaking_owner() -> str | None:
    """最近一次仍在生效的朗读窗口归属。"""
    return next(reversed(_windows().values()), {}).get("owner")


def is_speaking_for(owner: str | None) -> bool:
    """当前朗读是否属于指定会话；用于全双工只对自身播放关闭回声保护。"""
    return any(item.get("owner") == owner for item in _windows().values())


def should_suppress(owner: str) -> bool:
    windows = _windows()
    return bool(windows) and all(item.get("owner") != owner for item in windows.values())


def interrupt(owner: str | None = None) -> float:
    """指定会话只清自身朗读，省略会话时保留手动全停行为。"""
    with updating(speaking_path()):
        now = time.time()
        state = _read_payload(interrupt_path())
        if owner is None:
            state = {"ts": now}
            windows = {}
        else:
            previous = state.get("owners")
            if not isinstance(previous, dict):
                previous = {}
            owners = {key: ts for key, ts in previous.items()
                      if isinstance(ts, (float, int)) and ts > now - 86400}
            owners[owner] = now
            state["owners"] = owners
            windows = {key: item for key, item in _windows(now).items()
                       if (item.get("owner") or "default") != owner}
        state["latest"] = now
        write_atomic(interrupt_path(), state)
        write_atomic(speaking_path(), {"windows": windows})
        return now


def interrupted_since(started: float, *, owner: str | None = None) -> bool:
    """省略会话时查询任意打断，播放端按所属会话和全停时间判断。"""
    data = _read_payload(interrupt_path())
    try:
        scoped = data.get("latest") if owner is None else data.get("owners", {}).get(owner)
        return max(float(data.get("ts") or 0), float(scoped or 0)) >= float(started)
    except (ValueError, TypeError, AttributeError):
        return False


@contextmanager
def speaking(*, max_seconds: float | None = None, owner: str | None = None) -> Iterator[float]:
    window = MAX_SPEAK_SECONDS if max_seconds is None else float(max_seconds)
    key = uuid.uuid4().hex
    with updating(speaking_path()):
        started = time.time()
        windows = _windows(started)
        windows[key] = {"pid": os.getpid(), "started_at": started,
                        "until": started + window, "owner": owner}
        write_atomic(speaking_path(), {"windows": windows})
    try:
        yield started
    finally:
        with updating(speaking_path()):
            windows = _windows()
            if key in windows:
                # 已打断的窗口已被移除。正常完成时仅延长自己的尾音。
                windows[key] = {"started_at": started, "owner": owner,
                                "until": time.time() + TAIL_SECONDS}
                write_atomic(speaking_path(), {"windows": windows})


__all__ = [
    "MAX_SPEAK_SECONDS", "TAIL_SECONDS", "interrupt", "interrupt_path",
    "interrupted_since", "is_speaking", "speaking", "speaking_path",
    "is_speaking_for", "speaking_owner", "should_suppress",
]
