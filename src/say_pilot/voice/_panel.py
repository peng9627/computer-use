"""共享面板的显示控件，不触发监听、朗读或消息投递。"""

from __future__ import annotations

import sys
from typing import Any

BG = "#10161C"
SURFACE = "#1B242D"
CONTROL = "#293743"
HOVER = "#354957"
TEXT = "#F1F6F8"
MUTED = "#A8B9C5"
ACCENT = "#73E0C5"
ACTIVE = "#203F3C"
WARNING = "#FFB694"
FAMILY = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
SMALL = (FAMILY, -14)
BODY = (FAMILY, -16)
TITLE = (FAMILY, -16, "bold")
GUTTER = 12
INSET = 16


def configure_buttons(root: Any) -> None:
    from tkinter import ttk

    style = ttk.Style(root)
    style.theme_use("clam")
    for name, bg, fg, hover in (
        ("Listen", ACCENT, BG, "#96EBD6"),
        ("Pause", ACTIVE, ACCENT, "#28534B"),
        ("Action", CONTROL, TEXT, HOVER),
        ("Close", SURFACE, MUTED, CONTROL),
    ):
        button = f"{name}.TButton"
        style.configure(
            button, font=SMALL, padding=(10, 11), width=0, anchor="center",
            foreground=fg, background=bg, borderwidth=0, relief="flat",
            focuscolor=fg, focusthickness=1,
        )
        style.map(button, background=[("pressed", CONTROL), ("active", hover)],
                  foreground=[("pressed", TEXT), ("active", WARNING if name == "Close" else fg)])


def status_text(state: dict[str, Any]) -> str:
    if state.get("status") in {"error", "conflict"}:
        return "会话冲突" if state["status"] == "conflict" else "启动失败"
    if not state.get("running"):
        return "已暂停"
    if state.get("status") == "starting":
        return "启动中"
    if state.get("transcribing"):
        return "识别中"
    if state.get("last_error"):
        return "识别失败"
    return "监听中"


def delivery_text(state: dict[str, Any]) -> str:
    if state.get("sending"):
        return "发送中"
    if state.get("stop_reason") == "voice_command":
        return "本地指令"
    result = state.get("last_result")
    if not isinstance(result, dict) or not result:
        return ""
    if not result.get("ok"):
        return "发送失败"
    return "已排队" if result.get("woke") is False else "已发送"


class SessionRow:
    def __init__(self, panel: Any, key: str, thread_id: str) -> None:
        from tkinter import font, ttk

        tk = panel.tk
        self.key = key
        self.thread_id = thread_id
        self.frame = tk.Frame(panel.list_frame, bg=SURFACE, padx=INSET, pady=GUTTER)
        self.frame.pack(fill="x", pady=(0, GUTTER))
        self._title_font = font.Font(root=panel.root, font=TITLE)
        self._width = panel.width - 2 * (GUTTER + INSET)
        top = tk.Frame(self.frame, bg=SURFACE)
        top.pack(fill="x")
        self.status = tk.Label(top, font=SMALL, padx=9, pady=3)
        self.status.pack(side="right")
        self.title = tk.Label(top, font=self._title_font, fg=TEXT, bg=SURFACE, anchor="w")
        self.title.pack(side="left", fill="x", expand=True)
        self.project = tk.Label(self.frame, font=SMALL, fg=MUTED, bg=SURFACE, anchor="w")
        self.project.pack(fill="x")

        preview = tk.Frame(self.frame, bg=BG, padx=GUTTER, pady=8)
        preview.pack(fill="x", pady=(10, 8))
        caption = tk.Frame(preview, bg=BG)
        caption.pack(fill="x")
        tk.Label(caption, text="最新识别", font=SMALL, fg=MUTED, bg=BG).pack(side="left")
        self.delivery = tk.Label(caption, font=SMALL, bg=BG)
        self.delivery.pack(side="right")
        self.latest = tk.Label(
            preview, font=BODY, bg=BG, justify="left", anchor="w",
            wraplength=self._width - 2 * GUTTER - 8,
        )
        self.latest.pack(fill="x", pady=(4, 0))

        actions = tk.Frame(self.frame, bg=SURFACE)
        actions.pack(fill="x")
        self.toggle = ttk.Button(actions, command=lambda: panel._toggle(key))
        self.toggle.pack(side="left")
        self.interrupt = ttk.Button(
            actions, text="打断朗读", command=lambda: panel._interrupt_speak(key),
        )
        self.interrupt.pack(side="left", padx=(8, 0))
        self.close = ttk.Button(
            actions, text="关闭会话", style="Close.TButton", command=lambda: panel._close_row(key),
        )
        self.close.pack(side="right")
        for button in (self.toggle, self.interrupt, self.close):
            button.configure(cursor="hand2", takefocus=True)
            button.bind("<Return>", self._invoke)
            button.bind("<FocusIn>", lambda _event: panel.show_row(self.frame))
        self._snapshot: tuple | None = None

    @staticmethod
    def _invoke(event: Any) -> str:
        event.widget.invoke()
        return "break"

    def _fit(self, text: str, width: int) -> str:
        title = " ".join(text.split())
        if self._title_font.measure(title) <= width:
            return title
        low, high = 0, len(title)
        while low < high:
            middle = (low + high + 1) // 2
            if self._title_font.measure(title[:middle] + "…") <= width:
                low = middle
            else:
                high = middle - 1
        return title[:low] + "…"

    def update(self, project: str, state: dict[str, Any], speaking: bool) -> bool:
        running = bool(state.get("running"))
        status = status_text(state)
        delivery = delivery_text(state)
        first = str(state.get("first_transcript") or "")
        latest = str(state.get("last_transcript") or "")
        snapshot = (project, first, latest, running, status, delivery, speaking)
        if snapshot == self._snapshot:
            return False
        self._snapshot = snapshot
        suffix = f" · {self.key}" if project.endswith(f" · {self.key}") else ""
        available = self._width - (4 if first else 104) - self._title_font.measure(suffix)
        label = self._fit(project.removesuffix(suffix), available) + suffix
        self.title.configure(text=self._fit(first, self._width - 104) if first else label)
        self.project.configure(text=label if first else "等待首句命名")
        failed = status in {"会话冲突", "启动失败", "识别失败"}
        self.status.configure(
            text=status, fg=WARNING if failed else ACCENT if running else MUTED,
            bg=ACTIVE if running and not failed else CONTROL,
        )
        self.delivery.configure(text=delivery, fg=WARNING if delivery == "发送失败" else MUTED)
        placeholder = "等待语音…" if running else "开始监听后，识别文字会显示在这里"
        self.latest.configure(text=latest or placeholder, fg=TEXT if latest else MUTED)
        self.toggle.configure(
            text="暂停监听" if running else "开始监听",
            style="Pause.TButton" if running else "Listen.TButton",
        )
        self.interrupt.configure(style="Pause.TButton" if speaking else "Action.TButton")
        return True
