"""MCP 会话按需管理统一悬浮面板子进程。

所有会话共用一个置顶面板（列表形式，每个会话一行）：MCP server 在收到带 ``threadId``
的工具调用时先在会话注册表登记一行，再确保面板进程已启动；面板常驻，宿主退出后
对应行自动消失，全部宿主退出后面板自行关闭。用户关闭面板会写 closed 标记，宿主
不会自动把它加回来，直到再次 @ 插件（``voice_auto_start`` → ``reopen``）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

_START_FAILURE_WINDOW = 5.0


def widget_command(
    *,
    panel: bool = True,
    session_key: str | None = None,
    session_label: str | None = None,
) -> list[str]:
    command = [sys.executable, "-m", "computer_use.voice", "widget", "--managed"]
    if panel and not session_key:
        command.append("--panel")
    if session_key:
        command += ["--session-key", session_key]
    if session_label:
        command += ["--session-label", session_label]
    return command


def _clean_project(label: str | None) -> str:
    text = " ".join(str(label or "").split())
    return text[:60]


class VoiceWidgetHost:
    """启动、跟踪并结束由 MCP server 管理的悬浮语音窗。"""

    def __init__(
        self,
        *,
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
        popen: Callable[..., Any] | None = None,
        retry_seconds: float = 30.0,
        session_label: str | None = None,
        session_key: str | None = None,
        panel: bool = False,
    ) -> None:
        self._session_key = session_key
        self._panel = bool(panel and not session_key)
        self._command = (
            list(command) if command is not None
            else widget_command(
                panel=self._panel,
                session_key=session_key,
                session_label=session_label,
            )
        )
        self._default_label = _clean_project(session_label)
        self._base_env = env
        self._popen = popen or subprocess.Popen
        self._retry_seconds = retry_seconds
        self._process: Any | None = None
        self._started_at = 0.0
        self._retry_at = 0.0
        self._last_error: str | None = None
        self._dismissed = False
        self._lock = threading.Lock()
        self._session_keys: set[str] = set()

    def _environment(self) -> dict[str, str]:
        env = dict(os.environ if self._base_env is None else self._base_env)
        src_root = str(Path(__file__).resolve().parents[2])
        current = env.get("PYTHONPATH", "")
        parts = [part for part in current.split(os.pathsep) if part]
        if src_root not in parts:
            parts.insert(0, src_root)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        return env

    @staticmethod
    def _running(proc: Any) -> dict[str, Any]:
        return {"ok": True, "running": True, "pid": getattr(proc, "pid", None)}

    @staticmethod
    def _dismissed_result() -> dict[str, Any]:
        return {"ok": True, "running": False, "pid": None, "dismissed": True}

    def ensure_started(
        self,
        *,
        session_key: str | None = None,
        thread_id: str | None = None,
        project: str | None = None,
        reopen: bool = False,
    ) -> dict[str, Any]:
        """登记当前会话并确保共享面板在跑；关闭过面板时只有 reopen=True 才重开。"""
        from . import registry

        if session_key and thread_id:
            self._session_keys.add(session_key)
            registry.register(
                session_key, thread_id,
                _clean_project(project or self._default_label) or thread_id[:8],
            )
            if reopen:
                registry.reopen_session(session_key)
        if reopen:
            registry.clear_panel_closed()
        elif registry.panel_closed():
            return self._dismissed_result()
        existing = registry.panel_pid()
        if existing is not None and (self._process is None or self._process.poll() is not None):
            self._process = None
            return {"ok": True, "running": True, "pid": existing}
        with self._lock:
            if self._dismissed and not reopen:
                return self._dismissed_result()
            proc = self._process
            if proc is not None:
                code = proc.poll()
                if code is None:
                    return self._running(proc)
                self._process = None
                if code == 0:
                    self._dismissed = True
                    self._last_error = None
                    return self._dismissed_result()
                if time.monotonic() - self._started_at < _START_FAILURE_WINDOW:
                    self._last_error = (
                        f"悬浮语音窗启动后立即退出（退出码 {code}）；"
                        "检查 Python 是否带 Tk，以及当前会话能否显示窗口"
                    )
                    self._retry_at = time.monotonic() + self._retry_seconds
            if time.monotonic() < self._retry_at:
                return {
                    "ok": False, "running": False,
                    "error": self._last_error or "WIDGET_UNAVAILABLE",
                }
            kwargs: dict[str, Any] = {
                "stdin": subprocess.PIPE,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "env": self._environment(),
            }
            if sys.platform == "win32":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                if flags:
                    kwargs["creationflags"] = flags
            try:
                proc = self._popen(self._command, **kwargs)
            except Exception as exc:  # noqa: BLE001 - 浮窗失败不能阻断桌面工具
                self._last_error = f"无法启动悬浮语音窗：{exc}"
                self._retry_at = time.monotonic() + self._retry_seconds
                return {"ok": False, "running": False, "error": self._last_error}
            if self._panel:
                # 另一个会话可能抢先起了面板：等它写出心跳后直接复用，不再多开窗口。
                deadline = time.monotonic() + 1.2
                while time.monotonic() < deadline:
                    existing = registry.panel_pid()
                    if existing is not None:
                        break
                    if proc.poll() is not None:
                        break
                    time.sleep(0.05)
                if existing is not None:
                    try:
                        stream = getattr(proc, "stdin", None)
                        if stream is not None:
                            stream.close()
                    except (OSError, ValueError):
                        pass
                    self._process = None
                    self._started_at = time.monotonic()
                    self._retry_at = 0.0
                    self._last_error = None
                    return {"ok": True, "running": True, "pid": existing}
            self._process = proc
            self._started_at = time.monotonic()
            self._retry_at = 0.0
            self._last_error = None
            return self._running(proc)

    def reopen(self) -> dict[str, Any]:
        """清除用户主动关闭状态并重新显示悬浮窗。"""
        with self._lock:
            proc = self._process
            if proc is not None and proc.poll() is not None:
                self._process = None
            self._dismissed = False
            self._retry_at = 0.0
            self._last_error = None
        return self.ensure_started(reopen=True)

    def status(self) -> dict[str, Any]:
        with self._lock:
            if self._dismissed:
                return self._dismissed_result()
            proc = self._process
            if proc is None:
                return {
                    "ok": not bool(self._last_error), "running": False,
                    "pid": None, "error": self._last_error,
                }
            code = proc.poll()
            return {
                "ok": code is None, "running": code is None,
                "pid": getattr(proc, "pid", None), "exit_code": code,
                "error": None if code is None else self._last_error,
            }

    def stop(self) -> dict[str, Any]:
        from . import registry

        for key in tuple(self._session_keys):
            registry.remove(key, owner_pid=os.getpid())
        with self._lock:
            proc = self._process
            self._process = None
        if self._panel and registry.visible_sessions():
            return {"ok": True, "stopped": False, "shared": True}
        if proc is None:
            return {"ok": True, "stopped": False}
        stream = getattr(proc, "stdin", None)
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        try:
            if proc.poll() is None:
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
        return {"ok": True, "stopped": True}


def widget_activity_middleware(host: VoiceWidgetHost):
    """在 MCP 工具调用时登记当前会话并显示统一面板；非工具请求不触发。"""
    from . import session as voice_session

    def _tool_name(ctx: Any) -> str:
        params = getattr(ctx, "params", None)
        if isinstance(params, Mapping):
            name = params.get("name")
            if isinstance(name, str):
                return name
        return ""

    async def middleware(ctx: Any, call_next: Callable[..., Any]) -> Any:
        if getattr(ctx, "method", "") == "tools/call":
            meta = getattr(ctx, "meta", None)
            thread_id = voice_session.extract_thread_id(meta)
            if thread_id:
                key = voice_session.session_key_for(thread_id)
                try:
                    if _tool_name(ctx) == "voice_auto_start":
                        host.ensure_started(
                            session_key=key, thread_id=thread_id, reopen=True,
                        )
                    else:
                        host.ensure_started(session_key=key, thread_id=thread_id)
                except Exception:  # noqa: BLE001 - 浮窗失败不能阻断桌面工具
                    pass
                handle = voice_session.set_current_thread_id(thread_id)
                try:
                    return await call_next(ctx)
                finally:
                    voice_session.reset_current_thread_id(handle)
            if _tool_name(ctx) == "voice_auto_start":
                host.reopen()
            else:
                host.ensure_started()
        return await call_next(ctx)

    return middleware


__all__ = ["VoiceWidgetHost", "widget_activity_middleware", "widget_command"]
