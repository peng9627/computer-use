"""后台连续语音监听：把每句话作为用户消息送进宿主 agent 的当前会话。

用户用 ``@say-pilot`` 提及插件后，agent 调用 ``voice_auto_start`` 起一个
脱离 MCP 进程的后台守护：循环「录音 → 转写」，再用 ``codex queue`` 把文本写进当前
Codex 会话的待处理队列，并用 ``codex://threads/wake/<thread_id>`` 唤醒桌面端派发。
用户说「停止监听」时守护自行退出，也可以调 ``voice_auto_stop`` 结束。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..plugin_config import ConfigError, config_path
from . import barge_in
from ._process import is_listener, lifecycle_lock, reap_on_exit
from ._state import updating, write_atomic
from .endpoint import CONTINUOUS_MAX_SECONDS
from .session import session_key_for
from .stt import clean_transcript

_STATE_FILENAME = "voice-auto.json"
_LOG_FILENAME = "voice-auto.log"
_STOP_FILENAME = "voice-stop-all.json"
_ACTIVE_STATUSES = ("starting", "listening")

_STOP_PHRASES = (
    "停止监听", "停止语音", "停止聆听", "停止收音", "关闭监听", "关闭语音",
    "退出语音", "退出监听", "结束监听", "别听了", "不要听了", "不用听了",
    "stop listening", "stop voice", "stop the listening", "exit voice",
    "stop voice input",
)
_STOP_COMMAND = re.compile(
    r"(?:请你?|麻烦你?|please)?(?:现在)?(?:"
    + "|".join(phrase.replace(" ", "") for phrase in _STOP_PHRASES)
    + r")(?:吧|now)?(?:谢谢|please)?"
)
_VOICE_REPLY_HINT = (
    "\n\n（这条消息来自语音监听：回答时请先调用 voice_speak 朗读简短口头版，再给文字回复。）"
)


def _sanitize_key(session_key: str | None) -> str | None:
    if not session_key:
        return None
    key = re.sub(r"[^A-Za-z0-9_-]", "", str(session_key))[:32]
    return key or None


def _session_suffix(session_key: str | None) -> str:
    key = _sanitize_key(session_key)
    return f"-{key}" if key else ""


def state_path(session_key: str | None = None) -> Path:
    return config_path().with_name(f"voice-auto{_session_suffix(session_key)}.json")


def log_path(session_key: str | None = None) -> Path:
    return config_path().with_name(f"voice-auto{_session_suffix(session_key)}.log")


def stop_marker_path() -> Path:
    return config_path().with_name(_STOP_FILENAME)


def request_stop_all() -> None:
    """写入全局停止标记：其他悬浮窗看到后停止各自的本地监听。"""
    path = stop_marker_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"ts": time.time()}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def stop_marker_ts() -> float:
    try:
        value = json.loads(stop_marker_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0.0
    try:
        return float(value.get("ts") or 0.0)
    except (AttributeError, TypeError, ValueError):
        return 0.0


def stop_requested_since(ts: float) -> bool:
    return stop_marker_ts() > ts


def read_state(session_key: str | None = None) -> dict[str, Any]:
    try:
        raw = state_path(session_key).read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def write_state(state: dict[str, Any], session_key: str | None = None) -> None:
    path = state_path(session_key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, state)
    except OSError:
        pass


@lru_cache(maxsize=128)
def _is_zombie(pid: int, _second: int) -> bool:
    try:
        out = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True, text=True, timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.stdout.strip().startswith("Z")


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    pid = int(pid)
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001 - 权限不足或系统调用失败都按不在运行处理
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # 面板每 200 毫秒刷新多行。进程是否已退出仍逐次检查，只合并同秒的 ps。
    return not _is_zombie(pid, int(time.monotonic()))


def codex_home() -> Path:
    override = os.environ.get("CODEX_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def latest_thread_id(cwd: str | Path | None = None) -> str | None:
    """仅在宿主显式提供环境变量时返回 thread；不再按工作目录猜会话。"""
    del cwd
    env_thread = os.environ.get("CODEX_THREAD_ID", "").strip()
    return env_thread or None


def find_codex_cli() -> str | None:
    found = shutil.which("codex")
    if found:
        return found
    if sys.platform == "darwin":
        candidates = (
            Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
            Path.home() / "Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        )
        for candidate in candidates:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def _cli_command(cli: str, args: list[str]) -> list[str]:
    if sys.platform == "win32" and cli.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", cli, *args]
    return [cli, *args]


def wake_thread(thread_id: str) -> bool:
    url = f"codex://threads/wake/{thread_id}"
    try:
        if sys.platform == "win32":
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        command = ["open", "-g", url] if sys.platform == "darwin" else ["xdg-open", url]
        return subprocess.run(command, capture_output=True, timeout=10.0).returncode == 0
    except Exception:  # noqa: BLE001 - 唤醒失败不影响已入队的消息
        return False


def reply_hint_enabled() -> bool:
    """是否在语音消息末尾附加 voice_speak 提醒；默认开启。"""
    from ..plugin_config import load_config

    try:
        value = load_config().get("SAY_PILOT_VOICE_REPLY_HINT", "on")
    except ConfigError:
        return False
    return value.strip().lower() in ("1", "true", "yes", "on")


def format_voice_message(text: str) -> str:
    content = str(text or "").strip()
    return f"{content}{_VOICE_REPLY_HINT}" if reply_hint_enabled() else content


def deliver(text: str, thread_id: str, *, voice_reply: bool = True) -> dict[str, Any]:
    content = clean_transcript(str(text or ""))
    if not content:
        return {"ok": False, "error": "EMPTY_TEXT", "message": "没有可发送的语音文本"}
    message = format_voice_message(content) if voice_reply else content
    cli = find_codex_cli()
    if cli is None:
        return {
            "ok": False, "error": "CODEX_CLI_NOT_FOUND",
            "message": "找不到 codex 命令行",
            "hint": "确认 Codex 已安装且 codex 在 PATH 里",
        }
    try:
        proc = subprocess.run(
            _cli_command(cli, ["queue", "--thread", thread_id, f"--message={message}"]),
            capture_output=True, text=True, timeout=30.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": "CODEX_QUEUE_FAILED", "message": str(exc)}
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-300:]
        return {
            "ok": False, "error": "CODEX_QUEUE_FAILED",
            "message": detail or f"codex queue 退出码 {proc.returncode}",
        }
    result: dict[str, Any] = {"ok": True, "queued": True, "woke": wake_thread(thread_id)}
    if not result["woke"]:
        result["hint"] = "语音消息已入队，未能唤醒会话。无需重复发送"
    return result


def is_stop_phrase(text: str) -> bool:
    # 保留引号和问号，避免把讨论口令、否定句或提问当作关闭指令。
    normalized = re.sub(r"[\s,，。.!！]+", "", str(text or "").lower())
    return _STOP_COMMAND.fullmatch(normalized) is not None


def _public_state(state: dict[str, Any], alive: bool) -> dict[str, Any]:
    status = str(state.get("status") or "stopped")
    if not alive and status in _ACTIVE_STATUSES:
        status = "stopped"
    out: dict[str, Any] = {
        "ok": True,
        "running": alive and status in _ACTIVE_STATUSES,
        "status": status,
        "pid": state.get("pid") if alive else None,
        "session_key": state.get("session_key"),
        "thread_id": state.get("thread_id"),
        "project": state.get("project"),
        "language": state.get("language"),
        "delivered": int(state.get("delivered") or 0),
        "last_transcript": state.get("last_transcript"),
        "first_transcript": state.get("first_transcript"),
        "transcribing": alive and bool(state.get("transcribing")),
        "sending": alive and bool(state.get("sending")),
        "stt_provider": state.get("stt_provider"),
        "full_duplex": alive and status == "listening" and bool(state.get("full_duplex")),
        "updated_at": state.get("updated_at"),
    }
    for key in (
        "error", "message", "hint", "stop_reason", "last_result", "last_error",
        "full_duplex_error",
    ):
        if state.get(key) is not None:
            out[key] = state[key]
    return out


def _iter_states() -> list[tuple[str | None, dict[str, Any]]]:
    """扫描所有会话的状态文件（无后缀的是旧版/默认会话 state）。"""
    folder = config_path().parent
    try:
        paths = sorted(folder.glob("voice-auto*.json"))
    except OSError:
        return []
    out: list[tuple[str | None, dict[str, Any]]] = []
    for path in paths:
        name = path.name
        if name == _STATE_FILENAME:
            key: str | None = None
        elif name.startswith("voice-auto-") and name.endswith(".json"):
            key = name[len("voice-auto-"):-len(".json")]
        else:
            continue
        state = read_state(key)
        if state:
            out.append((key, state))
    return out


def _migrate_legacy_state(thread_id: str, session_key: str | None) -> dict[str, Any]:
    """只把 thread 精确匹配的旧默认状态迁移到新会话文件。

    旧版本把所有监听写进 ``voice-auto.json``。升级后不能按工作目录或“任意旧
    守护进程”复用，否则同一项目的多个会话仍会串线。只有调用方明确提供的
    thread_id 与旧状态完全相等时才迁移，并把副本写到派生 key。
    """
    key = _sanitize_key(session_key)
    if not key or state_path(key).exists():
        return {}
    legacy = read_state(None)
    if not legacy or str(legacy.get("thread_id") or "") != str(thread_id):
        return {}
    pid = legacy.get("pid")
    if not pid or not pid_alive(int(pid)):
        return {}
    if legacy.get("status") not in _ACTIVE_STATUSES:
        return {}
    migrated = dict(legacy)
    migrated["session_key"] = key
    migrated["migrated_from"] = _STATE_FILENAME
    migrated["updated_at"] = time.time()
    write_state(migrated, key)
    return migrated


def _read_state_for_request(
    session_key: str | None,
    thread_id: str | None = None,
) -> tuple[str | None, dict[str, Any]]:
    key = _sanitize_key(session_key)
    state = read_state(key)
    if (
        state
        and thread_id
        and str(state.get("thread_id") or "")
        not in ("", str(thread_id))
    ):
        state = dict(state)
        state["_session_key_conflict"] = True
        return key, state
    if state or not thread_id:
        return key, state
    migrated = _migrate_legacy_state(thread_id, key)
    return key, migrated


def status(
    session_key: str | None = None,
    *,
    thread_id: str | None = None,
) -> dict[str, Any]:
    key, state = _read_state_for_request(session_key, thread_id)
    alive = False
    if not state.get("_session_key_conflict") and state.get("status") in _ACTIVE_STATUSES:
        alive = pid_alive(state.get("pid"))
        if not alive:
            with lifecycle_lock(state_path(key)):
                # 检查旧进程期间，另一个宿主可能已经启动了新实例。
                key, state = _read_state_for_request(key, thread_id)
                if not state.get("_session_key_conflict") and state.get("status") in _ACTIVE_STATUSES:
                    alive = pid_alive(state.get("pid"))
                    if not alive:
                        state.update(status="stopped", full_duplex=False, sending=False,
                                     transcribing=False, updated_at=time.time())
                        write_state(state, key)
    if state.get("_session_key_conflict"):
        return {
            "ok": False,
            "running": False,
            "status": "conflict",
            "error": "SESSION_KEY_CONFLICT",
            "message": "会话 key 属于另一个 thread，拒绝读取其语音状态",
            "hint": "使用当前 MCP 请求派生的 session key",
            "session_key": key,
        }
    if not state:
        return {
            "ok": True, "running": False, "status": "stopped", "pid": None,
            "thread_id": None, "delivered": 0,
        }
    return _public_state(state, alive)


def _terminate(pid: int, *, thread_id: str, session_key: str | None) -> bool:
    if not is_listener(pid, thread_id, session_key):
        return False
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=10.0,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return False
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    if not is_listener(pid, thread_id, session_key):
        return False
    try:
        # 只有由 start_new_session 独立启动的监听器才能连同其子进程一起回收。
        if os.getsid(pid) == pid and os.getpgid(pid) == pid:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        return False
    return True


def stop(
    session_key: str | None = None,
    *,
    thread_id: str | None = None,
) -> dict[str, Any]:
    key = _sanitize_key(session_key)
    with lifecycle_lock(state_path(key)):
        return _stop_locked(key, thread_id, "manual")


def _stop_locked(key: str | None, thread_id: str | None, reason: str) -> dict[str, Any]:
    key, state = _read_state_for_request(key, thread_id)
    if state.get("_session_key_conflict"):
        return {
            "ok": False,
            "stopped": False,
            "running": False,
            "error": "SESSION_KEY_CONFLICT",
            "message": "会话 key 属于另一个 thread，拒绝停止其语音监听",
            "hint": "使用当前 MCP 请求派生的 session key",
            "session_key": key,
        }
    pid = state.get("pid")
    active = state.get("status") in _ACTIVE_STATUSES
    alive = active and bool(pid) and pid_alive(int(pid))
    legacy_state = state.get("migrated_from") == _STATE_FILENAME
    requested = False
    if alive:
        requested = _terminate(
            int(pid), session_key=None if legacy_state else key,
            thread_id=str(state.get("thread_id") or ""),
        )
        deadline = time.monotonic() + 1.5
        while requested and time.monotonic() < deadline and pid_alive(int(pid)):
            time.sleep(0.05)
    still = alive and pid_alive(int(pid))
    latest = read_state(key)
    same_instance = latest.get("pid") == pid and latest.get("started_at") == state.get("started_at")
    if active and not still and same_instance:
        if requested and sys.platform == "darwin":
            from .full_duplex import cleanup_stale_socket

            cleanup_stale_socket(None if legacy_state else key)
        state = latest
        state["status"] = "stopped"
        state["stop_reason"] = state.get("stop_reason") or reason
        state["full_duplex"] = False
        state["sending"] = False
        state["transcribing"] = False
        state["updated_at"] = time.time()
        state["running"] = False
        write_state(state, key)
        if legacy_state:
            legacy = read_state(None)
            if (
                str(legacy.get("thread_id") or "") == str(state.get("thread_id") or "")
                and int(legacy.get("pid") or 0) == int(state.get("pid") or 0)
            ):
                legacy["status"] = "stopped"
                legacy["stop_reason"] = state["stop_reason"]
                legacy["running"] = False
                legacy["full_duplex"] = False
                legacy["updated_at"] = state["updated_at"]
                write_state(legacy, None)
    return {
        "ok": not still,
        "stopped": bool(alive) and not still,
        "running": still,
        "pid": int(pid) if still and pid else None,
        "thread_id": state.get("thread_id") if state else None,
    }


def stop_all() -> dict[str, Any]:
    """停止所有会话的后台监听，并通知所有悬浮窗暂停本地监听。"""
    sessions: list[dict[str, Any]] = []
    request_stop_all()
    for key, state in _iter_states():
        if state.get("status") not in _ACTIVE_STATUSES:
            continue
        with lifecycle_lock(state_path(key)):
            result = _stop_locked(key, state.get("thread_id"), "widget_closed")
        sessions.append({
            "session_key": key, "pid": state.get("pid"),
            "stopped": result["stopped"], "ok": result["ok"],
        })
    return {
        "ok": all(item["ok"] for item in sessions),
        "stopped": sum(1 for item in sessions if item["stopped"]),
        "sessions": sessions,
    }


def _tail(path: Path, limit: int = 600) -> str:
    try:
        data = path.read_bytes()[-limit:]
    except OSError:
        return ""
    return data.decode("utf-8", "replace").strip()


def _child_environment() -> dict[str, str]:
    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[2])
    parts = [part for part in env.get("PYTHONPATH", "").split(os.pathsep) if part]
    if src_root not in parts:
        parts.insert(0, src_root)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def start(
    thread_id: str | None = None,
    language: str | None = None,
    session_key: str | None = None,
    project: str | None = None,
    *,
    wait_until_ready: bool = True,
) -> dict[str, Any]:
    tid = str(thread_id or "").strip() or latest_thread_id()
    if not tid:
        return {
            "ok": False, "running": False, "error": "THREAD_NOT_FOUND",
            "message": "没有找到当前的 Codex 会话",
            "hint": "在 Codex 会话里使用本技能，或显式传 thread_id",
        }
    # 会话 key 由 thread 派生：同一项目里两个会话的 thread 不同，key 就不同，
    # 不会再把语音投到别的会话；显式传入的 session_key 仍然优先（测试/调试）。
    key = _sanitize_key(session_key) or session_key_for(tid)
    with lifecycle_lock(state_path(key)):
        result = _start_locked(tid, key, language, project)
        if isinstance(result, dict):
            return result
        if not wait_until_ready:
            return _public_state(read_state(key), True)
    return _await_listening(result, tid, key)


def _start_locked(
    tid: str, key: str, language: str | None, project: str | None,
) -> dict[str, Any] | subprocess.Popen:
    from . import registry

    if registry.is_closed(key):
        return {"ok": False, "running": False, "error": "SESSION_CLOSED", "message": "该语音会话已关闭"}
    _, state = _read_state_for_request(key, tid)
    if state.get("_session_key_conflict"):
        return {
            "ok": False,
            "running": False,
            "error": "SESSION_KEY_CONFLICT",
            "message": "会话 key 属于另一个 thread，拒绝覆盖其语音状态",
            "hint": "使用当前 thread 派生的 session key",
            "session_key": key,
            "thread_id": state.get("thread_id"),
        }
    pid = state.get("pid")
    if state.get("status") in _ACTIVE_STATUSES and pid and pid_alive(int(pid)):
        if state.get("thread_id") == tid:
            out = _public_state(state, True)
            out["session_key"] = out.get("session_key") or key
            out["already_running"] = True
            return out
        return {
            "ok": False,
            "running": True,
            "error": "SESSION_KEY_CONFLICT",
            "message": "会话 key 已被另一个 thread 占用，拒绝覆盖其语音监听",
            "hint": "删除旧状态文件或使用当前 thread 派生的 session key",
            "session_key": key,
            "thread_id": state.get("thread_id"),
            "pid": int(pid),
        }

    log_file = log_path(key)
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        if log_file.exists() and log_file.stat().st_size > 200_000:
            log_file.unlink()
    except OSError:
        pass
    command = [
        sys.executable, "-m", "say_pilot.voice", "auto",
        "--thread", tid, "--parent-pid", str(os.getpid()),
        "--session-key", key,
    ]
    if language:
        command += ["--language", language]
    label = (project or Path.cwd().name or "").strip()
    if label:
        command += ["--project", label]
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "env": _child_environment(),
        "cwd": os.getcwd(),
        "close_fds": True,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    else:
        kwargs["start_new_session"] = True
    try:
        log_stream = open(log_file, "ab")
    except OSError:
        log_stream = None
    try:
        if log_stream is None:
            proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
        else:
            proc = subprocess.Popen(command, stdout=log_stream, stderr=subprocess.STDOUT, **kwargs)
    except OSError as exc:
        return {
            "ok": False, "running": False, "error": "SPAWN_FAILED",
            "message": f"无法启动语音监听进程：{exc}",
        }
    finally:
        if log_stream is not None:
            log_stream.close()
    reap_on_exit(proc)
    # 子进程导入模块时就能关窗。双方仅在登记 PID 时互斥，等待麦克风期间允许停止。
    with updating(state_path(key)):
        if read_state(key).get("pid") != proc.pid:
            now = time.time()
            write_state({
                "pid": proc.pid, "parent_pid": os.getpid(), "thread_id": tid,
                "status": "starting", "started_at": now, "updated_at": now,
                "session_key": key, "project": label, "language": language,
                "first_transcript": state.get("first_transcript"),
                "last_transcript": state.get("last_transcript"),
                "last_result": state.get("last_result"),
            }, key)
    return proc


def _await_listening(proc: subprocess.Popen, tid: str, key: str) -> dict[str, Any]:
    deadline = time.monotonic() + 4.0
    snapshot: dict[str, Any] = {}
    while time.monotonic() < deadline:
        snapshot = read_state(key)
        if snapshot.get("pid") != proc.pid or snapshot.get("status") == "stopped":
            return {
                "ok": False, "running": False, "error": "VOICE_AUTO_STOPPED",
                "message": "启动过程中语音监听已停止", "thread_id": tid,
            }
        if snapshot.get("status") == "error":
            return {
                "ok": False, "running": False,
                "error": snapshot.get("error") or "VOICE_AUTO_ERROR",
                "message": snapshot.get("message"),
                "hint": snapshot.get("hint"),
                "thread_id": tid, "pid": proc.pid,
            }
        if snapshot.get("status") == "listening" or proc.poll() is not None:
            break
        time.sleep(0.05)

    if proc.poll() is not None:
        tail = _tail(log_path(key))
        return {
            "ok": False, "running": False, "error": "VOICE_AUTO_EXITED",
            "message": tail or f"语音监听进程已退出（退出码 {proc.returncode}）",
            "hint": "检查麦克风权限与 STT 配置：say-pilot-voice check",
            "thread_id": tid,
        }
    out = _public_state(snapshot, True)
    out["session_key"] = out.get("session_key") or key
    out["already_running"] = False
    return out


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def _handle(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass


def _watch_parent(parent_pid: int, stop_event: threading.Event) -> None:
    while not stop_event.wait(1.5):
        if not pid_alive(parent_pid):
            stop_event.set()
            return


def run_auto(
    thread_id: str,
    *,
    language: str | None = None,
    max_seconds: float = CONTINUOUS_MAX_SECONDS,
    device: int | str | None = None,
    parent_pid: int | None = None,
    handle_signals: bool = True,
    session_key: str | None = None,
    project: str | None = None,
    full_duplex: bool = False,
) -> dict[str, Any]:
    from .capture import MicError
    from .pipeline import VoiceSession
    from .stt import SttConfig, SttError, TranscriptionClient

    key = _sanitize_key(session_key)
    started_at = time.time()
    stop_event = threading.Event()
    if handle_signals:
        _install_signal_handlers(stop_event)
    if parent_pid:
        threading.Thread(
            target=_watch_parent, args=(int(parent_pid), stop_event),
            daemon=True, name="say-pilot-voice-parent-watch",
        ).start()

    previous = read_state(key)
    if not key or previous.get("thread_id") != thread_id:
        previous = {}
    state: dict[str, Any] = {
        "pid": os.getpid(),
        "parent_pid": parent_pid,
        "session_key": key,
        "thread_id": thread_id,
        "project": project,
        "language": language,
        "status": "starting",
        "started_at": time.time(),
        "updated_at": time.time(),
        "delivered": 0,
        "last_transcript": previous.get("last_transcript"),
        "first_transcript": previous.get("first_transcript"),
        "last_result": previous.get("last_result"),
        "stt_provider": None,
        "full_duplex": False,
    }
    with updating(state_path(key)):
        write_state(state, key)
    session: VoiceSession | None = None
    listener: Any = None
    failed = False
    try:
        from . import registry

        if parent_pid and key and registry.is_closed(key):
            state["stop_reason"] = "widget_closed"
            return state
        # 连续监听一句只识别一次：原生 Speech 识别串行执行，中途停顿触发的
        # 提前转写会占住识别器，让最终结果排队等待数秒。
        session = VoiceSession(
            TranscriptionClient(SttConfig.from_env(language=language)),
            language=language,
            early=False,
        )
        if stop_event.is_set() or stop_requested_since(started_at):
            return state
        if full_duplex and device is None:
            from .full_duplex import FullDuplexError, FullDuplexListener

            candidate = FullDuplexListener(
                session_key=key,
                max_ms=int(max_seconds * 1000),
            )
            try:
                candidate.start()
                listener = candidate
                state["full_duplex"] = True
            except FullDuplexError as exc:
                state["full_duplex"] = False
                state["full_duplex_error"] = str(exc)
                try:
                    candidate.stop()
                except Exception:  # noqa: BLE001 - 清理失败不影响旧链路回退
                    pass
        elif full_duplex:
            state["full_duplex_error"] = "指定了录音设备，继续使用旧的录音链路"
        if stop_event.is_set() or stop_requested_since(started_at):
            return state
        state["status"] = "listening"
        state["updated_at"] = time.time()
        write_state(state, key)
        while not stop_event.is_set():
            if stop_requested_since(started_at):
                state.update(
                    status="stopped", stop_reason="widget_closed",
                    updated_at=time.time(),
                )
                break
            version = barge_in.generation(key)
            interrupted = False
            if listener is not None:
                item = listener.next_utterance(timeout=0.25)
                if stop_event.is_set():
                    break
                if item is None:
                    if listener.error or not listener.running:
                        state["full_duplex"] = False
                        state["full_duplex_error"] = (
                            listener.error or "全双工监听已停止，回退旧录音链路"
                        )
                        state["updated_at"] = time.time()
                        write_state(state, key)
                        listener.stop()
                        listener = None
                    continue
                pcm = bytes(item.get("pcm") or b"")
                version = item.get("generation", version)
                interrupted = bool(item.get("barge_in"))
                reason = str(item.get("reason") or "silence")
                if not pcm:
                    if interrupted:
                        barge_in.release(key, generation=version)
                    continue
            else:
                recording = session.next_recording(
                    max_seconds=max_seconds, device=device, stop_event=stop_event,
                )
                if recording is None:
                    continue
                pcm, reason = recording
                if stop_event.is_set() or reason == "cancelled":
                    break
                if not pcm:
                    continue
            # 完成采集的用户消息按录音顺序投递。版本号只控制旧动作失效和解除暂停。
            state.update(transcribing=True, updated_at=time.time())
            write_state(state, key)
            try:
                text = clean_transcript(session.transcribe(pcm))
            except SttError as exc:
                if interrupted:
                    barge_in.release(key, generation=version)
                state.update(
                    transcribing=False,
                    last_error={
                        "error": "STT_ERROR", "message": str(exc),
                        "hint": getattr(exc, "hint", None),
                    },
                    stt_provider=getattr(session.stt, "last_provider", None),
                    updated_at=time.time(),
                )
                write_state(state, key)
                time.sleep(0.3)
                continue
            state["transcribing"] = False
            state["stt_provider"] = getattr(session.stt, "last_provider", None)
            state.pop("last_error", None)
            if not text:
                if interrupted:
                    barge_in.release(key, generation=version)
                state["updated_at"] = time.time()
                write_state(state, key)
                continue
            # 转写期间用户点了停止（或关窗）：这句话不再投递，避免停下之后又冒出一条语音回复。
            if stop_event.is_set() or stop_requested_since(started_at):
                state.update(
                    status="stopped",
                    stop_reason="manual" if stop_event.is_set() else "widget_closed",
                    updated_at=time.time(),
                )
                break
            if is_stop_phrase(text):
                if interrupted:
                    barge_in.release(key, generation=version)
                state.pop("last_result", None)
                state.update(
                    status="stopped", stop_reason="voice_command",
                    last_transcript=text, updated_at=time.time(),
                )
                break
            # 投递可能需要等待宿主响应。先让面板展示本句，不能沿用上一句的回执。
            state.pop("last_result", None)
            state.update(last_transcript=text, sending=True, updated_at=time.time())
            if not state.get("first_transcript"):
                state["first_transcript"] = text
            write_state(state, key)
            if stop_event.is_set() or stop_requested_since(started_at):
                break
            result = deliver(text, thread_id)
            state["sending"] = False
            state["updated_at"] = time.time()
            state["last_result"] = result
            if interrupted:
                barge_in.release(key, generation=version)
            if result.get("ok"):
                state["delivered"] = int(state.get("delivered") or 0) + 1
                for field in ("error", "message", "hint"):
                    state.pop(field, None)
            else:
                state["error"] = result.get("error") or "DELIVER_FAILED"
                state["message"] = result.get("message")
                state["hint"] = result.get("hint")
            write_state(state, key)
    except (ConfigError, SttError, MicError) as exc:
        state.update(
            status="error", error="MIC_ERROR" if isinstance(exc, MicError) else type(exc).__name__,
            message=str(exc),
            hint=getattr(exc, "hint", None), updated_at=time.time(),
        )
        failed = True
    finally:
        if listener is not None:
            try:
                listener.stop()
            except Exception:  # noqa: BLE001 - 收尾清理不能影响状态落盘
                pass
        if session is not None:
            session.close()
        state["status"] = "error" if failed else "stopped"
        state["transcribing"] = False
        state["sending"] = False
        state["full_duplex"] = False
        state["running"] = False
        state["updated_at"] = time.time()
        write_state(state, key)
    return state


__all__ = [
    "codex_home",
    "deliver",
    "find_codex_cli",
    "format_voice_message",
    "is_stop_phrase",
    "latest_thread_id",
    "log_path",
    "pid_alive",
    "read_state",
    "run_auto",
    "request_stop_all",
    "start",
    "state_path",
    "status",
    "stop",
    "stop_all",
    "stop_marker_path",
    "stop_marker_ts",
    "stop_requested_since",
    "wake_thread",
    "write_state",
]
