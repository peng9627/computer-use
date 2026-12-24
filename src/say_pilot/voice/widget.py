"""悬浮语音按钮：显式开始 / 暂停连续监听，并复用现有语音链路。

静音检测完全在本机完成；没有识别到人声时不会请求 STT。默认只转写并复制到
剪贴板，传 ``execute=True`` 才会执行本地快命令。整个组件不调用 LLM。
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..plugin_config import ConfigError, config_path
from .capture import MicError
from . import barge_in, full_duplex, inbox
from .endpoint import CONTINUOUS_MAX_SECONDS
from .pipeline import VoiceSession, listen_once, process_pcm
from .stt import SttConfig, SttError, TranscriptionClient

EventCallback = Callable[[dict[str, Any]], None]
ListenFn = Callable[..., dict[str, Any]]


def _interrupt_playback(key: str | None) -> bool:
    from . import echo

    if key is None:
        full_duplex.interrupt_all_listeners()
    else:
        full_duplex.interrupt_listener(key)
    try:
        echo.interrupt(key)
    except OSError:
        return False
    return True


class VoiceLoop:
    """在后台连续执行单句监听，直到调用 :meth:`stop`。"""

    def __init__(
        self,
        cu: Any,
        *,
        max_seconds: float = CONTINUOUS_MAX_SECONDS,
        language: str | None = None,
        execute: bool = False,
        on_event: EventCallback | None = None,
        listen_fn: ListenFn | None = None,
        session_key: str | None = None,
        full_duplex: bool = False,
    ) -> None:
        self.cu = cu
        self.max_seconds = max_seconds
        self.language = language
        self.execute = execute
        self.on_event = on_event
        self.session_key = session_key
        self.full_duplex = full_duplex
        self._custom_listen = listen_fn is not None
        self._listen = listen_fn or listen_once
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._listener: full_duplex.FullDuplexListener | None = None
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
                name="say-pilot-voice-loop",
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            listener = self._listener
        if listener is not None:
            listener.request_stop()

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(event)

    def _run(self, stop_event: threading.Event, session_id: str) -> None:
        session: VoiceSession | None = None
        listener: Any = None
        inbox.append_session_start(session_id, session_key=self.session_key)
        try:
            config = SttConfig.from_env(language=self.language)
            session = VoiceSession(
                TranscriptionClient(config), language=self.language, early=False
            )
            if stop_event.is_set():
                return
            if self.full_duplex and not self._custom_listen:
                candidate = full_duplex.FullDuplexListener(
                    session_key=self.session_key,
                    max_ms=int(self.max_seconds * 1000),
                )
                self._listener = candidate
                try:
                    if stop_event.is_set():
                        return
                    candidate.start()
                    listener = candidate
                except full_duplex.FullDuplexError:
                    self._listener = None
                    try:
                        candidate.stop()
                    except Exception:  # noqa: BLE001 - 回退旧链路前尽力清理
                        pass
            while not stop_event.is_set():
                version = barge_in.generation(self.session_key)
                if listener is not None:
                    item = listener.next_utterance(timeout=0.25)
                    if stop_event.is_set():
                        break
                    if item is None:
                        if listener.error or not listener.running:
                            self._listener = None
                            try:
                                listener.stop()
                            except Exception:  # noqa: BLE001
                                pass
                            listener = None
                        continue
                    pcm = bytes(item.get("pcm") or b"")
                    version = item.get("generation", version)
                    if not pcm:
                        continue
                    result = process_pcm(
                        self.cu, session, pcm,
                        reason=str(item.get("reason") or "silence"),
                        execute=self.execute, allow_risky=False,
                        session_key=self.session_key,
                        release_barge_in=self.execute,
                        generation=version, stop_event=stop_event,
                    )
                    if item.get("barge_in") and not str(result.get("transcript") or "").strip():
                        barge_in.release(self.session_key, generation=version)
                else:
                    listen_kwargs = {}
                    if not self._custom_listen:
                        listen_kwargs["session_key"] = self.session_key
                        listen_kwargs["release_barge_in"] = self.execute
                        listen_kwargs["continuous"] = True
                    result = self._listen(
                        self.cu, session=session, max_seconds=self.max_seconds,
                        execute=self.execute, allow_risky=False, stop_event=stop_event,
                        **listen_kwargs,
                    )
                if result.get("cancelled") or stop_event.is_set():
                    break
                if version != barge_in.generation(self.session_key):
                    continue
                if result.get("transcript"):
                    inbox.append_transcript(
                        session_id, str(result.get("transcript") or ""),
                        matched=bool(result.get("matched")),
                        ok=bool(result.get("ok")),
                        session_key=self.session_key,
                        generation=version,
                    )
                    self._emit({"type": "transcript", "result": result})
                    continue
                if result.get("error") in ("NO_SPEECH", "MUTED"):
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
            self._listener = None
            if listener is not None:
                try:
                    listener.stop()
                except Exception:  # noqa: BLE001 - 窗口关闭时确保原生进程退出
                    pass
            if session is not None:
                session.close()
            inbox.append_session_paused(session_id, session_key=self.session_key)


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
        max_seconds: float = CONTINUOUS_MAX_SECONDS,
        language: str | None = None,
        execute: bool = False,
        managed: bool = False,
        session_key: str | None = None,
        session_label: str | None = None,
    ) -> None:
        import tkinter as tk

        self.tk = tk
        self.language = language
        self.session_key = session_key
        self.session_label = (session_label or "").strip()
        self._display_name = " · ".join(
            part for part in (self.session_label, self.session_key) if part
        )
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.loop = VoiceLoop(
            cu, max_seconds=max_seconds, language=language, execute=execute,
            on_event=self.events.put, session_key=session_key,
            full_duplex=full_duplex.enabled(),
        )
        self._listening = False
        self._managed = managed
        self._parent_gone = threading.Event()
        self._closed = False
        self._auto_active = False
        self._auto_mode = False
        self._auto_unavailable = False
        self._poll_count = 0
        self._slot, self._slot_file = self._claim_slot()
        self._stop_marker_seen = self._read_stop_marker()

        self.root = tk.Tk()
        self.root.title(f"语音输入 · {self._display_name}" if self._display_name else "语音输入")
        self.root.resizable(False, False)
        self.root.configure(bg=self.BG)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.97)
        except tk.TclError:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        family = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
        if managed:
            initial_status = (
                f"{self._display_name} · 点击开始"
                if self._display_name else "MCP 已连接 · 点击开始"
            )
        else:
            initial_status = (
                f"{self._display_name} · 已暂停 · 点击开始"
                if self._display_name else "已暂停 · 点击开始"
            )
        self.status_var = tk.StringVar(value=initial_status)
        self.button_var = tk.StringVar(value="开始监听")
        card = tk.Frame(
            self.root, bg=self.BG, highlightbackground=self.BORDER,
            highlightcolor=self.BORDER, highlightthickness=1,
        )
        card.pack(fill="both", expand=True)
        self.status_label = tk.Label(
            card, textvariable=self.status_var, bg=self.BG, fg=self.TEXT,
            font=(family, 12), justify="left", anchor="w", width=26,
            wraplength=230, height=2,
        )
        self.status_label.pack(side="left", fill="both", expand=True, padx=(14, 6), pady=10)
        self.close_button = tk.Label(
            card, text="关闭", bg=self.BG, fg=self.MUTED,
            font=(family, 11), padx=10, pady=9, cursor="hand2",
        )
        self.close_button.bind("<Button-1>", lambda _event: self.close())
        self.close_button.bind(
            "<Enter>", lambda _event: self.close_button.configure(fg=self.TEXT)
        )
        self.close_button.bind(
            "<Leave>", lambda _event: self.close_button.configure(fg=self.MUTED)
        )
        self.close_button.pack(side="right", padx=(0, 12), pady=18)
        self.button = tk.Label(
            card, textvariable=self.button_var, bg=self.START, fg="white",
            font=(family, 12, "bold"), padx=14, pady=9, cursor="hand2",
        )
        self.button.bind("<Button-1>", lambda _event: self.toggle())
        self.button.bind("<Enter>", lambda _event: self._style_button(hover=True))
        self.button.bind("<Leave>", lambda _event: self._style_button(hover=False))
        self.button.pack(side="right", padx=(0, 8), pady=18)
        self.interrupt_button = tk.Label(
            card, text="打断朗读", bg=self.BG, fg=self.MUTED,
            font=(family, 11), padx=10, pady=9, cursor="hand2",
        )
        self.interrupt_button.bind("<Button-1>", lambda _event: self._interrupt_speak())
        self.interrupt_button.bind(
            "<Enter>", lambda _event: self.interrupt_button.configure(fg=self.TEXT)
        )
        self.interrupt_button.bind(
            "<Leave>", lambda _event: self.interrupt_button.configure(fg=self.MUTED)
        )
        self.interrupt_button.pack(side="right", padx=(0, 4), pady=18)

        self.root.update_idletasks()
        width = max(380, self.root.winfo_reqwidth())
        height = max(76, self.root.winfo_reqheight())
        x = max(16, self.root.winfo_screenwidth() - width - 24)
        rows = max(1, (self.root.winfo_screenheight() - 72 - 80) // (height + 12))
        y = 72 + (self._slot % rows) * (height + 12)
        y = min(y, max(72, self.root.winfo_screenheight() - height - 80))
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.bind("<Escape>", lambda _event: self.close())
        self.root.after(50, self._poll)

    def toggle(self) -> None:
        if self._auto_active:
            self._stop_auto("已暂停 · 点击开始")
            return
        if self._listening:
            self._pause("已暂停 · 麦克风已关闭")
            return
        self._stop_marker_seen = self._read_stop_marker()
        if self._managed and self._start_auto():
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
        if self._listening or self._auto_active:
            color = "#92400E" if hover else self.STOP
        else:
            color = "#1D4ED8" if hover else self.START
        self.button.configure(bg=color)

    @staticmethod
    def _read_stop_marker() -> float:
        try:
            from . import auto

            return auto.stop_marker_ts()
        except Exception:  # noqa: BLE001 - 标记不可读不影响悬浮窗
            return 0.0

    def _claim_slot(self) -> tuple[int, Path | None]:
        try:
            from . import auto

            folder = config_path().parent / "widget-slots"
            folder.mkdir(parents=True, exist_ok=True)
            used: set[int] = set()
            for path in folder.glob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    pid = int(data.get("pid") or 0)
                    slot = int(data.get("slot") or 0)
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    continue
                if pid and auto.pid_alive(pid):
                    used.add(slot)
                else:
                    try:
                        path.unlink()
                    except OSError:
                        pass
            slot = next((i for i in range(8) if i not in used), len(used))
            path = folder / f"{self.session_key or 'standalone'}-{os.getpid()}.json"
            path.write_text(
                json.dumps({
                    "pid": os.getpid(), "slot": slot, "session_key": self.session_key,
                }),
                encoding="utf-8",
            )
            return slot, path
        except Exception:  # noqa: BLE001 - 槽位登记失败时退回默认位置
            return 0, None

    def _start_auto(self) -> bool:
        if self._auto_unavailable:
            return False
        try:
            from . import auto

            state = auto.read_state(self.session_key)
            thread_id = str(state.get("thread_id") or "").strip() or auto.latest_thread_id()
            if not thread_id:
                return False
            result = auto.start(
                thread_id=thread_id, language=self.language, session_key=self.session_key,
            )
        except Exception:  # noqa: BLE001 - 自动监听不可用时退回本地监听
            return False
        if result.get("ok") and result.get("running"):
            self._auto_active = True
            self._auto_mode = True
            self._auto_unavailable = False
            self.button_var.set("暂停监听")
            self._style_button(hover=False)
            self.status_var.set("正在监听 · 自动发送到当前会话")
            return True
        if result.get("error") in ("THREAD_NOT_FOUND", "CODEX_CLI_NOT_FOUND"):
            self._auto_unavailable = True
        return False

    def _stop_auto(self, message: str) -> None:
        try:
            from . import auto

            auto.stop(self.session_key)
        except Exception:  # noqa: BLE001 - 停止失败由状态轮询纠正
            pass
        self._auto_active = False
        self._auto_mode = True
        self.button_var.set("开始监听")
        self._style_button(hover=False)
        self.status_var.set(message)

    def _refresh_auto(self) -> None:
        try:
            from . import auto

            snapshot = auto.status(self.session_key)
        except Exception:  # noqa: BLE001 - 状态轮询失败不打断悬浮窗
            return
        running = bool(snapshot.get("running"))
        if running == self._auto_active:
            return
        self._auto_active = running
        if running:
            self._auto_mode = True
            self._auto_unavailable = False
            self._stop_marker_seen = self._read_stop_marker()
            if self._listening:
                self._pause("正在监听 · 自动发送到当前会话")
            self.button_var.set("暂停监听")
            self._style_button(hover=False)
            self.status_var.set("正在监听 · 自动发送到当前会话")
        elif not self._listening:
            self.button_var.set("开始监听")
            self._style_button(hover=False)
            self.status_var.set("已暂停 · 点击开始")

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
            self.close(broadcast=False)
            return
        self._poll_count += 1
        if self._poll_count % 10 == 1 and hasattr(self, "interrupt_button"):
            try:
                from . import echo

                self.interrupt_button.configure(
                    fg=self.TEXT if echo.is_speaking() else self.MUTED
                )
            except self.tk.TclError:
                return
        if self._poll_count % 20 == 0:
            marker = self._read_stop_marker()
            if marker > self._stop_marker_seen:
                self._stop_marker_seen = marker
                if self._listening:
                    self._pause("已停止监听 · 其他会话关闭了窗口")
                if self._auto_active:
                    self._auto_active = False
                    self.button_var.set("开始监听")
                    self._style_button(hover=False)
                    self.status_var.set("已停止监听 · 其他会话关闭了窗口")
        if self._poll_count % 40 == 0:
            self._refresh_auto()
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

    def _interrupt_speak(self) -> None:
        key = getattr(self, "session_key", None) or full_duplex.DEFAULT_SESSION_KEY
        if not _interrupt_playback(key):
            self.status_var.set("打断状态写入失败，请检查目录权限")

    def close(self, *, broadcast: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        self.loop.stop()
        slot_file = getattr(self, "_slot_file", None)
        if slot_file is not None:
            try:
                slot_file.unlink()
            except OSError:
                pass
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass
        try:
            from . import auto

            if broadcast:
                auto.stop_all()
            else:
                auto.stop(self.session_key)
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
                name="say-pilot-widget-parent-watch",
            ).start()
        self.root.mainloop()


class VoicePanel:
    """全机唯一的置顶语音面板：列表展示所有 MCP 会话，每行独立开始/暂停/关闭。

    行数据来自 :mod:`say_pilot.voice.registry`（MCP 进程登记）与各会话的
    ``voice-auto-<key>.json`` 状态文件；关闭窗口会停止全部会话的监听。
    """

    BG = FloatingVoiceWidget.BG
    BORDER = FloatingVoiceWidget.BORDER
    TEXT = FloatingVoiceWidget.TEXT
    MUTED = FloatingVoiceWidget.MUTED
    START = FloatingVoiceWidget.START
    STOP = FloatingVoiceWidget.STOP
    ROW_BG = "#1F2937"

    def __init__(
        self,
        *,
        language: str | None = None,
        managed: bool = True,
    ) -> None:
        import tkinter as tk

        from . import registry

        self.tk = tk
        self.language = language
        self._managed = managed
        self._closed = False
        self._rows: dict[str, dict[str, Any]] = {}
        self._tick_count = 0
        self._idle_ticks = 0
        self._last_beat = 0.0

        self.root = tk.Tk()
        self.root.title("语音监听")
        self.root.resizable(False, False)
        self.root.configure(bg=self.BG)
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.97)
        except tk.TclError:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        family = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
        self._family = family

        card = tk.Frame(
            self.root, bg=self.BG, highlightbackground=self.BORDER,
            highlightcolor=self.BORDER, highlightthickness=1,
        )
        card.pack(fill="both", expand=True)
        self.header_var = tk.StringVar(value="语音监听 · 等待会话…")
        header = tk.Label(
            card, textvariable=self.header_var, bg=self.BG, fg=self.TEXT,
            font=(family, 12, "bold"), anchor="w", padx=14, pady=8,
        )
        header.pack(fill="x")
        self.list_frame = tk.Frame(card, bg=self.BG)
        self.list_frame.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.empty_label = tk.Label(
            self.list_frame, text="暂无会话", bg=self.BG, fg=self.MUTED,
            font=(family, 11), padx=6, pady=12, anchor="w",
        )

        self.root.update_idletasks()
        width = 420
        x = max(16, self.root.winfo_screenwidth() - width - 24)
        self.root.geometry(f"{width}x120+{x}+72")
        self.root.bind("<Escape>", lambda _event: self.close())
        registry.write_panel_pid(os.getpid())
        self._last_beat = time.time()
        self.root.after(100, self._tick)

    # -- 渲染 -------------------------------------------------------------
    def _short(self, text: Any, limit: int) -> str:
        clean = " ".join(str(text or "").split())
        return clean if len(clean) <= limit else clean[: limit - 1] + "…"

    @staticmethod
    def _status_text(state: dict[str, Any]) -> str:
        if state.get("running"):
            status = str(state.get("status") or "listening")
            return "正在监听" if status == "listening" else "正在启动…"
        status = str(state.get("status") or "stopped")
        if status == "error":
            return "出错：" + str(state.get("error") or "未知错误")
        return "已暂停"

    def _make_row(self, entry: dict[str, Any], label: str) -> dict[str, Any]:
        tk = self.tk
        key = str(entry.get("session_key") or "")
        row_bg = self.ROW_BG
        frame = tk.Frame(self.list_frame, bg=row_bg, highlightbackground=self.BORDER,
                         highlightthickness=1)
        frame.pack(fill="x", pady=(0, 6))
        top = tk.Frame(frame, bg=row_bg)
        top.pack(fill="x", padx=10, pady=(6, 0))
        title = tk.Label(top, text=label, bg=row_bg, fg=self.TEXT,
                         font=(self._family, 12, "bold"), anchor="w")
        title.pack(side="left")
        status_var = tk.StringVar(value="已暂停")
        status = tk.Label(top, textvariable=status_var, bg=row_bg, fg=self.MUTED,
                          font=(self._family, 10), anchor="e")
        status.pack(side="right")
        first_var = tk.StringVar(value="")
        first = tk.Label(frame, textvariable=first_var, bg=row_bg, fg=self.MUTED,
                         font=(self._family, 10), anchor="w", justify="left",
                         wraplength=380)
        first.pack(fill="x", padx=10, pady=(2, 4))
        buttons = tk.Frame(frame, bg=row_bg)
        buttons.pack(fill="x", padx=10, pady=(0, 6))
        toggle_var = tk.StringVar(value="开始监听")
        toggle = tk.Label(buttons, textvariable=toggle_var, bg=self.START, fg="white",
                          font=(self._family, 11, "bold"), padx=12, pady=5, cursor="hand2")
        toggle.bind("<Button-1>", lambda _e, k=key: self._toggle(k))
        toggle.pack(side="left")
        interrupt_btn = tk.Label(buttons, text="打断朗读", bg=row_bg, fg=self.MUTED,
                                 font=(self._family, 11), padx=10, pady=5, cursor="hand2")
        interrupt_btn.bind("<Button-1>", lambda _e, k=key: self._interrupt_speak(k))
        interrupt_btn.pack(side="left", padx=(8, 0))
        close_btn = tk.Label(buttons, text="关闭", bg=row_bg, fg=self.MUTED,
                             font=(self._family, 11), padx=10, pady=5, cursor="hand2")
        close_btn.bind("<Button-1>", lambda _e, k=key: self._close_row(k))
        close_btn.pack(side="left", padx=(8, 0))
        return {
            "frame": frame, "title": title, "status_var": status_var,
            "first_var": first_var, "toggle": toggle, "toggle_var": toggle_var,
            "interrupt": interrupt_btn, "close": close_btn, "running": False,
        }

    def _labels(self, rows: list[dict[str, Any]]) -> dict[str, str]:
        counts: dict[str, int] = {}
        for entry in rows:
            project = str(entry.get("project") or "未命名项目")
            counts[project] = counts.get(project, 0) + 1
        out: dict[str, str] = {}
        for entry in rows:
            project = str(entry.get("project") or "未命名项目")
            key = str(entry.get("session_key") or "")
            if counts[project] > 1:
                out[key] = f"{project} · {key}"
            else:
                out[key] = project
        return out

    def _refresh(self) -> None:
        from . import echo, registry

        rows = registry.visible_sessions()
        labels = self._labels(rows)
        wanted = [str(entry.get("session_key") or "") for entry in rows]
        if wanted != list(self._rows.keys()):
            for row in self._rows.values():
                try:
                    row["frame"].destroy()
                except self.tk.TclError:
                    pass
            self._rows = {}
            if not rows:
                self.empty_label.pack(anchor="w")
            else:
                self.empty_label.pack_forget()
            for entry in rows:
                key = str(entry.get("session_key") or "")
                self._rows[key] = self._make_row(entry, labels.get(key, key))
            self.root.update_idletasks()
            self.root.geometry(
                f"420x{max(96, 56 + 92 * len(rows))}+"
                f"{max(16, self.root.winfo_screenwidth() - 444)}+72"
            )
        for entry in rows:
            key = str(entry.get("session_key") or "")
            row = self._rows.get(key)
            if row is None:
                continue
            state = entry.get("state") or {}
            running = bool(state.get("running"))
            row["status_var"].set(self._status_text(state))
            first_text = state.get("first_transcript") or state.get("last_transcript") or ""
            row["first_var"].set(self._short(first_text, 48) if first_text else "（还没有语音）")
            row["interrupt"].configure(fg=self.TEXT if echo.is_speaking() else self.MUTED)
            if running != row["running"]:
                row["running"] = running
                row["toggle_var"].set("暂停监听" if running else "开始监听")
                row["toggle"].configure(bg=self.STOP if running else self.START)
        self.header_var.set(f"语音监听 · {len(rows)} 个会话")

    # -- 动作 -------------------------------------------------------------
    def _toggle(self, key: str) -> None:
        from . import auto, registry

        state = auto.status(key)
        if state.get("running"):
            auto.stop(key)
            return
        entry = registry.read_entry(key)
        thread_id = str(entry.get("thread_id") or state.get("thread_id") or "").strip()
        if not thread_id:
            return
        auto.start(
            thread_id=thread_id, language=self.language,
            session_key=key, project=str(entry.get("project") or ""),
        )

    def _close_row(self, key: str) -> None:
        from . import auto, registry

        auto.stop(key)
        registry.mark_closed(key)
        self._refresh()

    def _interrupt_speak(self, key: str | None = None) -> None:
        if _interrupt_playback(key):
            self.header_var.set("已打断朗读 · 继续监听")
        else:
            self.header_var.set("打断状态写入失败，请检查目录权限")

    # -- 轮询与生命周期 ---------------------------------------------------
    def _tick(self) -> None:
        if self._closed:
            return
        from . import registry

        self._tick_count += 1
        try:
            self._refresh()
        except self.tk.TclError:
            return
        now = time.time()
        if now - self._last_beat > 1.5:
            registry.write_panel_pid(os.getpid())
            self._last_beat = now
        if self._tick_count % 5 == 0:
            from . import auto

            registry.prune_dead()
            alive = any(
                auto.pid_alive(int(entry.get("pid") or 0))
                for entry in registry.entries()
            )
            self._idle_ticks = 0 if alive else self._idle_ticks + 1
            if self._idle_ticks >= 8:
                self.close(broadcast=False)
                return
        self.root.after(300, self._tick)

    def close(self, *, broadcast: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.root.destroy()
        except self.tk.TclError:
            pass
        from . import auto, registry

        if broadcast:
            auto.stop_all()
            registry.mark_all_closed()
            registry.mark_panel_closed()
        registry.clear_panel_pid(os.getpid())

    def run(self) -> None:
        self.root.mainloop()
