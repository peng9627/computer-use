"""语音面板和后台监听进程的生命周期。"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from subprocess import Popen


def reap_on_exit(process: Popen) -> None:
    # 关窗通知可能来自另一个进程，只有启动者能回收子进程。
    if isinstance(process, Popen):
        threading.Thread(
            target=process.wait, daemon=True, name=f"say-pilot-wait-{process.pid}",
        ).start()


@contextmanager
def lifecycle_lock(target: Path):
    """同一会话的启动与停止互斥，不占用朗读和打断的状态锁。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.with_suffix(".lifecycle").open("a+b") as guard:
        if os.name == "posix":
            import fcntl

            fcntl.flock(guard, fcntl.LOCK_EX)
        else:
            import msvcrt

            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        yield


def is_listener(pid: int, thread_id: str, session_key: str | None) -> bool:
    """状态文件可能比进程活得久。发信号前核实目标的启动参数。"""
    if pid <= 1 or pid == os.getpid() or not thread_id:
        return False
    if sys.platform == "win32":
        command = [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            f'(Get-CimInstance Win32_Process -Filter "ProcessId={int(pid)}").CommandLine',
        ]
    else:
        command = ["ps", "-ww", "-p", str(pid), "-o", "command="]
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return False
    args = result.stdout.strip().replace('"', "").split()
    if result.returncode or "auto" not in args:
        return False
    index = args.index("auto")
    module = args[max(0, index - 2):index] == ["-m", "say_pilot.voice"]
    script = index > 0 and Path(args[index - 1]).stem == "say-pilot-voice"
    if not (module or script) or "-c" in args[:index]:
        return False
    options = args[index + 1:]

    def option(name: str) -> str | None:
        try:
            return options[options.index(name) + 1]
        except (ValueError, IndexError):
            return None

    if option("--thread") != thread_id:
        return False
    if "--session-key" not in options:
        from .session import session_key_for

        return session_key is None or session_key == session_key_for(thread_id)
    return option("--session-key") == session_key
