"""悬浮语音窗到 MCP 会话的本地事件队列。

悬浮窗只负责采集与转写；agent 通过 ``voice_next`` 工具读取队列。
队列只保存在本机，不经过任何外部服务，也不触发 LLM。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from ..plugin_config import config_path
from . import barge_in

_INBOX_FILENAME = "voice-inbox.jsonl"
_MAX_INBOX_BYTES = 1_000_000


def _session_suffix(session_key: str | None) -> str:
    key = re.sub(r"[^A-Za-z0-9_-]", "", str(session_key or ""))[:32]
    return f"-{key}" if key else ""


def inbox_path(session_key: str | None = None) -> Path:
    """与插件配置放在同一目录；测试里 ``SAY_PILOT_CONFIG`` 会一并隔离。"""
    return config_path().with_name(f"voice-inbox{_session_suffix(session_key)}.jsonl")


def new_session_id() -> str:
    return uuid.uuid4().hex


def _append(event: dict[str, Any], session_key: str | None = None) -> None:
    path = inbox_path(session_key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _MAX_INBOX_BYTES:
            path.unlink()
    except OSError:
        pass
    payload = dict(event)
    payload.setdefault("ts", time.time())
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)
            stream.flush()
    except OSError:
        pass


def append_session_start(session: str, *, session_key: str | None = None) -> None:
    _append({"type": "session_start", "session": session}, session_key)


def append_transcript(
    session: str,
    text: str,
    *,
    matched: bool = False,
    ok: bool = True,
    session_key: str | None = None,
    generation: int | None = None,
) -> None:
    content = str(text or "").strip()
    if not content:
        return
    _append({
        "type": "transcript",
        "session": session,
        "text": content,
        "matched": bool(matched),
        "ok": bool(ok),
        "generation": barge_in.generation(session_key) if generation is None else generation,
    }, session_key)


def append_session_paused(session: str, *, session_key: str | None = None) -> None:
    _append({"type": "session_paused", "session": session}, session_key)


def read_events(session_key: str | None = None) -> list[dict[str, Any]]:
    try:
        raw = inbox_path(session_key).read_text(encoding="utf-8")
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


__all__ = [
    "append_session_paused",
    "append_session_start",
    "append_transcript",
    "inbox_path",
    "new_session_id",
    "read_events",
]
