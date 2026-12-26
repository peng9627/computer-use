"""统一悬浮面板的会话注册表：每个 MCP 会话一行，跨进程共享。

MCP server 进程在收到带 ``threadId`` 的工具调用时登记一行（session_key、thread、项目名、
宿主 pid）；面板进程轮询该目录渲染列表。宿主退出后 pid 失效，面板自动移除对应行；
用户点行内「关闭」或关闭面板窗口时写入 closed 标记，宿主不会自动把它加回来，
直到用户再次 @ 插件（``voice_auto_start`` → ``reopen``）。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ..plugin_config import config_path
from ._process import lifecycle_lock
from ._state import write_atomic

#: 面板心跳超过这个时间视为已退出（防止 pid 复用误判）。
HEARTBEAT_TTL = 8.0


def _base_dir() -> Path:
    return config_path().parent


def sessions_dir() -> Path:
    return _base_dir() / "widget-sessions"


def panel_pid_path() -> Path:
    return _base_dir() / "widget-panel.json"


def panel_closed_path() -> Path:
    return _base_dir() / "widget-closed.json"


def _pid_alive(pid: int | None) -> bool:
    from .auto import pid_alive

    return bool(pid) and pid_alive(pid)


def _write_json(path: Path, data: dict[str, Any]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, data)
        return True
    except OSError:
        return False


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _entry_path(session_key: str) -> Path:
    return sessions_dir() / f"{session_key}.json"


def read_entry(session_key: str) -> dict[str, Any]:
    return _read_json(_entry_path(session_key))


def is_closed(session_key: str) -> bool:
    return bool(read_entry(session_key).get("closed"))


def register(
    session_key: str,
    thread_id: str,
    project: str,
    *,
    pid: int | None = None,
    reopen: bool = False,
) -> bool:
    """登记或刷新一个会话行；已被用户关闭的会话保持关闭，返回 False。"""
    if not session_key:
        return False
    path = _entry_path(session_key)
    with lifecycle_lock(path):
        existing = read_entry(session_key)
        if existing.get("closed") and not reopen:
            return False
        now = time.time()
        return _write_json(path, {
            "session_key": session_key,
            "thread_id": thread_id,
            "project": project,
            "pid": int(pid or os.getpid()),
            "created_at": float(existing.get("created_at") or now),
            "updated_at": now,
            "closed": False,
        })


def reopen_session(session_key: str) -> bool:
    """清除某个会话的 closed 标记（用户再次 @ 插件时）。"""
    path = _entry_path(session_key)
    with lifecycle_lock(path):
        entry = read_entry(session_key)
        if not entry:
            return False
        entry.update(closed=False, updated_at=time.time())
        return _write_json(path, entry)


def mark_closed(session_key: str) -> None:
    path = _entry_path(session_key)
    with lifecycle_lock(path):
        entry = read_entry(session_key)
        if entry:
            entry.update(closed=True, updated_at=time.time())
            _write_json(path, entry)


def mark_all_closed() -> None:
    for entry in entries():
        mark_closed(str(entry.get("session_key") or ""))


def remove(session_key: str, *, owner_pid: int | None = None) -> None:
    """删除登记；给了 owner_pid 时只删属于该进程的行（避免误删别的宿主）。"""
    path = _entry_path(session_key)
    with lifecycle_lock(path):
        if owner_pid is not None:
            entry = read_entry(session_key)
            if entry and int(entry.get("pid") or 0) != int(owner_pid):
                return
        try:
            path.unlink()
        except OSError:
            pass


def entries() -> list[dict[str, Any]]:
    folder = sessions_dir()
    try:
        paths = sorted(folder.glob("*.json"))
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for path in paths:
        entry = _read_json(path)
        if entry.get("session_key"):
            out.append(entry)
    return out


def visible_sessions() -> list[dict[str, Any]]:
    """面板要显示的行：宿主仍存活、未被关闭；附带该会话的监听状态快照。"""
    from . import auto

    out: list[dict[str, Any]] = []
    for entry in entries():
        key = str(entry.get("session_key") or "")
        if entry.get("closed"):
            continue
        if not _pid_alive(int(entry.get("pid") or 0)):
            continue
        row = dict(entry)
        row["state"] = auto.status(key, thread_id=entry.get("thread_id"))
        out.append(row)
    out.sort(key=lambda item: float(item.get("created_at") or 0.0))
    return out


def prune_dead() -> None:
    """清掉宿主已经退出的登记，避免目录无限增长。"""
    for entry in entries():
        pid = int(entry.get("pid") or 0)
        if not _pid_alive(pid):
            remove(str(entry.get("session_key") or ""), owner_pid=pid)


def panel_pid() -> int | None:
    """返回仍在运行的共享面板进程 pid；心跳过期或进程不在时返回 None。"""
    info = _read_json(panel_pid_path())
    pid = int(info.get("pid") or 0)
    if not pid or not _pid_alive(pid):
        return None
    beat = float(info.get("updated_at") or 0.0)
    if time.time() - beat > HEARTBEAT_TTL:
        return None
    return pid


def write_panel_pid(pid: int) -> None:
    _write_json(panel_pid_path(), {"pid": int(pid), "updated_at": time.time()})


def clear_panel_pid(pid: int | None = None) -> None:
    info = _read_json(panel_pid_path())
    if pid is not None and int(info.get("pid") or 0) not in (0, int(pid)):
        return
    try:
        panel_pid_path().unlink()
    except OSError:
        pass


def panel_closed() -> bool:
    """用户是否主动关闭过面板（关闭后不再自动弹出，直到 voice_auto_start）。"""
    return bool(_read_json(panel_closed_path()).get("closed"))


def mark_panel_closed() -> None:
    _write_json(panel_closed_path(), {"closed": True, "ts": time.time()})


def clear_panel_closed() -> None:
    try:
        panel_closed_path().unlink()
    except OSError:
        pass


__all__ = [
    "clear_panel_closed",
    "clear_panel_pid",
    "entries",
    "is_closed",
    "mark_all_closed",
    "mark_closed",
    "mark_panel_closed",
    "panel_closed",
    "panel_pid",
    "panel_pid_path",
    "prune_dead",
    "read_entry",
    "register",
    "reopen_session",
    "remove",
    "sessions_dir",
    "visible_sessions",
    "write_panel_pid",
]
