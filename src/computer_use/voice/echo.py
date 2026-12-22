"""TTS 回声抑制：朗读期间记录一个跨进程的“正在出声”窗口。

``tts.speak`` 播放前写入标记，播放结束再留一小段尾音窗口；录音端（``capture``）
在每帧检查这个标记，命中就暂停采集并丢弃当前这句，避免把自己的朗读录回成新的语音输入。
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..plugin_config import config_path

_SPEAK_FILENAME = "voice-speaking.json"
TAIL_SECONDS = 0.4
MAX_SPEAK_SECONDS = 65.0


def speaking_path() -> Path:
    return config_path().with_name(_SPEAK_FILENAME)


def _read_payload() -> dict:
    try:
        data = json.loads(speaking_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_payload(payload: dict) -> None:
    path = speaking_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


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


def is_speaking(now: float | None = None) -> bool:
    payload = _read_payload()
    if not payload:
        return False
    try:
        until = float(payload.get("until") or 0.0)
        pid = int(payload.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    if until <= current:
        return False
    if pid and not _pid_alive(pid):
        return False
    return True


@contextmanager
def speaking() -> Iterator[None]:
    started = time.time()
    _write_payload({
        "pid": os.getpid(),
        "started_at": started,
        "until": started + MAX_SPEAK_SECONDS,
    })
    try:
        yield
    finally:
        # 尾音窗口不带 pid：播放进程即使马上退出，也要留够回声消散的时间。
        _write_payload({
            "started_at": started,
            "until": time.time() + TAIL_SECONDS,
        })


__all__ = ["MAX_SPEAK_SECONDS", "TAIL_SECONDS", "is_speaking", "speaking", "speaking_path"]
