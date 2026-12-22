"""MCP 会话按需管理悬浮语音窗子进程。

MCP server 在第一次收到工具调用时启动悬浮窗，因此它只随使用 MCP 的会话出现；
子进程通过 stdin 管道感知 MCP 进程退出，宿主退出时窗口自动关闭。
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
    session_key: str | None = None,
    session_label: str | None = None,
) -> list[str]:
    command = [sys.executable, "-m", "computer_use.voice", "widget", "--managed"]
    if session_key:
        command += ["--session-key", session_key]
    if session_label:
        command += ["--session-label", session_label]
    return command


class VoiceWidgetHost:
    """启动、跟踪并结束由 MCP server 管理的悬浮语音窗。"""

    def __init__(
        self,
        *,
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
        popen: Callable[..., Any] | None = None,
        retry_seconds: float = 30.0,
        session_key: str | None = None,
        session_label: str | None = None,
    ) -> None:
        self._command = (
            list(command) if command is not None
            else widget_command(session_key, session_label)
        )
        self._base_env = env
        self._popen = popen or subprocess.Popen
        self._retry_seconds = retry_seconds
        self._process: Any | None = None
        self._started_at = 0.0
        self._retry_at = 0.0
        self._last_error: str | None = None
        self._dismissed = False
        self._lock = threading.Lock()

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

    def ensure_started(self) -> dict[str, Any]:
        with self._lock:
            if self._dismissed:
                return self._dismissed_result()
            proc = self._process
            if proc is not None:
                code = proc.poll()
                if code is None:
                    return self._running(proc)
                self._process = None
                if code == 0:
                    # 用户主动关闭悬浮窗：本 MCP 会话内不再自动弹出，
                    # 只有显式重新开启语音监听（reopen）才会恢复。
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
        return self.ensure_started()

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
        with self._lock:
            proc = self._process
            self._process = None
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
    """在 MCP 首次工具调用时显示悬浮窗；非工具请求不触发。"""

    def _tool_name(ctx: Any) -> str:
        params = getattr(ctx, "params", None)
        if isinstance(params, Mapping):
            name = params.get("name")
            if isinstance(name, str):
                return name
        return ""

    async def middleware(ctx: Any, call_next: Callable[..., Any]) -> Any:
        if getattr(ctx, "method", "") == "tools/call":
            if _tool_name(ctx) == "voice_auto_start":
                host.reopen()
            else:
                host.ensure_started()
        return await call_next(ctx)

    return middleware


__all__ = ["VoiceWidgetHost", "widget_activity_middleware", "widget_command"]
