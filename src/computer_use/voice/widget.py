"""悬浮语音按钮：显式开始 / 暂停连续监听，并复用现有语音链路。

静音检测完全在本机完成；没有识别到人声时不会请求 STT。默认只转写并复制到
剪贴板，传 ``execute=True`` 才会执行本地快命令。整个组件不调用 LLM。
"""

from __future__ import annotations

import queue
import sys
import threading
from typing import Any, Callable

from ..plugin_config import ConfigError
from .capture import MicError
from . import inbox
from .pipeline import VoiceSession, listen_once
from .stt import SttConfig, SttError, TranscriptionClient

EventCallback = Callable[[dict[str, Any]], None]
ListenFn = Callable[..., dict[str, Any]]


class VoiceLoop:
    """在后台连续执行单句监听，直到调用 :meth:`stop`。"""

    def __init__(
        self,
        cu: Any,
        *,
        max_seconds: float = 15.0,
        language: str | None = None,
        execute: bool = False,
        on_event: EventCallback | None = None,
        listen_fn: ListenFn | None = None,
    ) -> None:
        self.cu = cu
        self.max_seconds = max_seconds
        self.language = language
        self.execute = execute
        self.on_event = on_event
        self._listen = listen_fn or listen_once
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._session_id: str | None = None

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread and thread.is_alive() and not self._stop_event.is_set())

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if not self._stop_event.is_set():
                    return False
                self._thread.join(timeout=0.3)
                if self._thread.is_alive():
                    return False
            stop_event = threading.Event()
            self._stop_event = stop_event
            session_id = inbox.new_session_id()
            self._session_id = session_id
            thread = threading.Thread(
                target=self._run, args=(stop_event, session_id), daemon=True,
                name="computer-use-voice-loop",
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self) -> None:
        self._stop_event.set()

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(event)

    def _run(self, stop_event: threading.Event, session_id: str) -> None:
        session: VoiceSession | None = None
        inbox.append_session_start(session_id)
        try:
            config = SttConfig.from_env(language=self.language)
            session = VoiceSession(
                TranscriptionClient(config), language=self.language, early=False
            )
            while not stop_event.is_set():
                result = self._listen(
                    self.cu, session=session, max_seconds=self.max_seconds,
                    execute=self.execute, allow_risky=False, stop_event=stop_event,
                )
                if result.get("cancelled") or stop_event.is_set():
                    break
                if result.get("transcript"):
                    inbox.append_transcript(
                        session_id, str(result.get("transcript") or ""),
                        matched=bool(result.get("matched")),
                        ok=bool(result.get("ok")),
                    )
                    self._emit({"type": "transcript", "result": result})
                    continue
                if result.get("error") == "NO_SPEECH":
                    continue
                self._emit({"type": "result", "result": result})
        except (MicError, SttError, ConfigError) as e:
            if not stop_event.is_set():
                self._emit({
                    "type": "error", "message": str(e),
                    "hint": getattr(e, "hint", None),
                })
        except Exception as e:  # noqa: BLE001 - 悬浮窗需要显示异常而不是静默退出
            if not stop_event.is_set():
                self._emit({"type": "error", "message": f"语音监听异常：{e}", "hint": None})
        finally:
            if session is not None:
                session.close()
            inbox.append_session_paused(session_id)


class FloatingVoiceWidget:
    """置顶的小窗口：一个按钮切换开始 / 暂停连续语音输入。"""

    BG = "#111827"
    BORDER = "#374151"
    TEXT = "#F3F4F6"
    MUTED = "#D1D5DB"
    START = "#2563EB"
    STOP = "#B45309"

    def __init__(
        self,
        cu: Any,
        *,
        max_seconds: float = 15.0,
        language: str | None = None,
        execute: bool = False,
        managed: bool = False,
    ) -> None:
        import tkinter as tk

        self.tk = tk
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.loop = VoiceLoop(
            cu, max_seconds=max_seconds, language=language, execute=execute,
            on_event=self.events.put,
        )
        self._listening = False
        self._managed = managed
        self._parent_gone = threading.Event()
        self._closed = False

        self.root = tk.Tk()
        self.root.title("语音输入")
        self.root.resizable(False, False)
        self.root.configure(bg=self.BG)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.97)
        except tk.TclError:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        family = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
        initial_status = "MCP 已连接 · 点击开始" if managed else "已暂停 · 点击开始"
        self.status_var = tk.StringVar(value=initial_status)
        self.button_var = tk.StringVar(value="开始监听")
        card = tk.Frame(
            self.root, bg=self.BG, highlightbackground=self.BORDER,
            highlightcolor=self.BORDER, highlightthickness=1,
        )
        card.pack(fill="both", expand=True)
        self.status_label = tk.Label(
            card, textvariable=self.status_var, bg=self.BG, fg=self.TEXT,
            font=(family, 12), justify="left", anchor="w", width=22,
            wraplength=190, height=2,
        )
        self.status_label.pack(side="left", fill="both", expand=True, padx=(14, 6), pady=10)
        self.button = tk.Label(
            card, textvariable=self.button_var, bg=self.START, fg="white",
            font=(family, 12, "bold"), padx=14, pady=9, cursor="hand2",
        )
        self.button.bind("<Button-1>", lambda _event: self.toggle())
        self.button.bind("<Enter>", lambda _event: self._style_button(hover=True))
        self.button.bind("<Leave>", lambda _event: self._style_button(hover=False))
        self.button.pack(side="right", padx=(0, 12), pady=18)

        self.root.update_idletasks()
        width = max(340, self.root.winfo_reqwidth())
        height = max(76, self.root.winfo_reqheight())
        x = max(16, self.root.winfo_screenwidth() - width - 24)
        self.root.geometry(f"{width}x{height}+{x}+72")
        self.root.bind("<Escape>", lambda _event: self.close())
        self.root.after(50, self._poll)

    def toggle(self) -> None:
        if self._listening:
            self._pause("已暂停 · 麦克风已关闭")
            return
        if self.loop.start():
            self._listening = True
            self.button_var.set("暂停监听")
            self._style_button(hover=False)
            self.status_var.set("正在监听 · 静音时不发请求")
        else:
            self.status_var.set("正在结束上一轮监听…")

    def _pause(self, message: str) -> None:
        self.loop.stop()
        self._listening = False
        self.button_var.set("开始监听")
        self._style_button(hover=False)
        self.status_var.set(message)

    def _style_button(self, *, hover: bool) -> None:
        if self._listening:
            color = "#92400E" if hover else self.STOP
        else:
            color = "#1D4ED8" if hover else self.START
        self.button.configure(bg=color)

    def _copy_to_clipboard(self, text: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except self.tk.TclError:
            pass

    @staticmethod
    def _short(text: str, limit: int = 26) -> str:
        clean = " ".join(text.split())
        return clean if len(clean) <= limit else clean[: limit - 1] + "…"

    def _on_transcript(self, result: dict[str, Any]) -> None:
        text = str(result.get("transcript") or "").strip()
        if not text:
            return
        if result.get("ok") and result.get("matched"):
            self.status_var.set(f"已执行：{self._short(text)}")
            return
        self._copy_to_clipboard(text)
        if result.get("ok"):
            self.status_var.set(f"已复制：{self._short(text)}")
        else:
            error = str(result.get("error") or "操作未执行")
            self.status_var.set(f"已复制；{error}：{self._short(text, 18)}")

    def _poll(self) -> None:
        if self._parent_gone.is_set():
            self.close()
            return
        try:
            while True:
                event = self.events.get_nowait()
                kind = event.get("type")
                if kind == "transcript":
                    self._on_transcript(event["result"])
                elif kind == "error":
                    self._pause(f"失败：{self._short(str(event.get('message') or ''), 30)}")
                elif kind == "result":
                    result = event.get("result") or {}
                    message = str(result.get("message") or result.get("error") or "未识别到有效语音")
                    self.status_var.set(self._short(message, 34))
        except queue.Empty:
            pass
        except self.tk.TclError:
            return
        self.root.after(50, self._poll)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.loop.stop()
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass
        try:
            from . import auto

            auto.stop()
        except Exception:  # noqa: BLE001 - 关闭悬浮窗不能因清理失败而卡住
            pass

    def _watch_parent(self) -> None:
        stream = sys.stdin
        if stream is None:
            return
        reader = getattr(stream, "buffer", stream)
        try:
            while reader.read(1):
                pass
        except (OSError, ValueError):
            pass
        self._parent_gone.set()

    def run(self) -> None:
        if self._managed:
            threading.Thread(
                target=self._watch_parent, daemon=True,
                name="computer-use-widget-parent-watch",
            ).start()
        self.root.mainloop()
