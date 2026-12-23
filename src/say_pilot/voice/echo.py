"""TTS 回声抑制：朗读期间记录一个跨进程的“正在出声”窗口。

``tts.speak`` 播放前写入标记，播放结束再留一小段尾音窗口；录音端（``capture``）
在每帧检查这个标记，命中就暂停采集并丢弃当前这句，避免把自己的朗读录回成新的语音输入。
悬浮面板点“打断朗读”时调用 interrupt()：写入打断时刻并立即清掉静音窗口，
朗读进程轮询到打断后终止播放，录音端就能马上继续监听。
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
_INTERRUPT_FILENAME = "voice-interrupt.json"
TAIL_SECONDS = 0.4
MAX_SPEAK_SECONDS = 65.0


def speaking_path() -> Path:
    return config_path().with_name(_SPEAK_FILENAME)


def interrupt_path() -> Path:
    return config_path().with_name(_INTERRUPT_FILENAME)


def _read_payload() -> dict:
    try:
        data = json.loads(speaking_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_atomic(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _write_payload(payload: dict) -> None:
    _write_atomic(speaking_path(), payload)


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


def interrupt() -> float:
    """请求立即停止当前朗读，并解除录音端的静音窗口。"""
    now = time.time()
    _write_atomic(interrupt_path(), {"ts": now})
    _write_payload({})
    return now


def interrupted_since(started: float) -> bool:
    """started 之后是否收到过打断请求（更早的打断不影响新的朗读）。"""
    try:
        data = json.loads(interrupt_path().read_text(encoding="utf-8"))
        ts = float(data.get("ts") or 0.0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return ts >= float(started)


@contextmanager
def speaking(*, max_seconds: float | None = None) -> Iterator[float]:
    started = time.time()
    window = MAX_SPEAK_SECONDS if max_seconds is None else float(max_seconds)
    _write_payload({
        "pid": os.getpid(),
        "started_at": started,
        "until": started + window,
    })
    try:
        yield started
    finally:
        if interrupted_since(started):
            payload = _read_payload()
            try:
                owner = float(payload.get("started_at") or 0.0)
            except (TypeError, ValueError):
                owner = 0.0
            if owner == started:
                _write_payload({})
        else:
            # 尾音窗口不带 pid：播放进程即使马上退出，也要留够回声消散的时间。
            _write_payload({
                "started_at": started,
                "until": time.time() + TAIL_SECONDS,
            })


__all__ = [
    "MAX_SPEAK_SECONDS", "TAIL_SECONDS", "interrupt", "interrupt_path",
    "interrupted_since", "is_speaking", "speaking", "speaking_path",
]
