"""监听器、面板与朗读进程共享的小型状态文件。"""

import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

if os.name == "posix":
    import fcntl

_lock = Lock()


@contextmanager
def updating(target: Path):
    # 替换 JSON 会改变 inode，比较并更新时锁定独立文件。
    target.parent.mkdir(parents=True, exist_ok=True)
    with _lock, target.with_suffix(".lock").open("a") as guard:
        if os.name == "posix":
            fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def write_atomic(target: Path, payload: dict) -> None:
    temporary = target.with_name(f"{target.name}.{os.getpid()}.{time.time_ns()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
