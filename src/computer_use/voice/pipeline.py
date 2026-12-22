"""语音会话：停顿处提前转写，说完若没有新语音就复用那份结果。

这是 freefall ``audio/early.py`` 的核心思路：用户「说完」比「松开按键 / 端点静音
到点」早几百毫秒，这段等待不该再叠加一次转写。说话中途停顿触发一次后台转写；
若之后没人再开口（最终音频长度与停顿那一刻完全一致），直接采用它。
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event

from .endpoint import EndpointDetector
from .stt import TranscriptionClient


class VoiceSession:
    def __init__(
        self,
        stt: TranscriptionClient,
        *,
        sample_rate: int = 16000,
        language: str | None = None,
        early: bool = True,
    ) -> None:
        self.stt = stt
        self.sample_rate = sample_rate
        self.language = language
        self.early = early
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="computer-use-stt")
        self._early: Future[str] | None = None
        self._early_len = -1
        warm_up = getattr(self.stt, "warm_up", None)
        if callable(warm_up):
            warm_up()

    def new_detector(self, *, max_ms: int = 15000) -> EndpointDetector:
        return EndpointDetector(self.sample_rate, max_ms=max_ms)

    def on_pause(self, pcm: bytes) -> None:
        if not self.early or not pcm:
            return
        self._early_len = len(pcm)
        self._early = self._pool.submit(
            self.stt.transcribe, pcm, self.sample_rate, self.language
        )

    def transcribe(self, pcm: bytes) -> str:
        """最终转写：音频没再增长就用停顿时的提前结果，否则完整转一遍。"""
        future = self._early
        self._early = None
        if future is not None and len(pcm) == self._early_len:
            try:
                return future.result().strip()
            except Exception:  # noqa: BLE001 - 提前转写失败要回退到完整转写
                pass
        return self.stt.transcribe(pcm, self.sample_rate, self.language).strip()

    def close(self) -> None:
        self._pool.shutdown(wait=False)


def dispatch_transcript(cu, text: str, *, allow_risky: bool = False) -> dict:
    """把一句话交给本地快命令；未命中时标记 ``needs_model`` 让调用方交给模型。"""
    from ..types import ComputerUseError

    text = text.strip()
    if not text:
        return {"transcript": text, "matched": False, "needs_model": False, "ok": False,
                "hint": "没有识别到语音内容"}
    try:
        out = cu.quick(text, allow_risky=allow_risky)
    except ComputerUseError as e:
        return {"transcript": text, "matched": True, "ok": False, "error": str(e.code),
                "message": e.message, "hint": e.hint}
    result = dict(out)
    result["transcript"] = text
    if not out.get("matched"):
        result["needs_model"] = True
    return result


def listen_once(
    cu,
    *,
    session: VoiceSession | None = None,
    max_seconds: float = 15.0,
    device: int | str | None = None,
    execute: bool = True,
    allow_risky: bool = False,
    stop_event: Event | None = None,
) -> dict:
    """录一句话并处理：转写 → 本地快命令（未命中则标记 needs_model）。"""
    from .capture import record_utterance
    from . import echo

    own = session is None
    session = session or VoiceSession(TranscriptionClient())
    try:
        detector = session.new_detector(max_ms=int(max_seconds * 1000))
        pcm, reason = record_utterance(
            detector, sample_rate=session.sample_rate, device=device,
            on_pause=session.on_pause, stop_event=stop_event,
            should_pause=echo.is_speaking,
        )
        if reason == "cancelled":
            return {"ok": False, "error": "CANCELLED", "cancelled": True, "reason": reason}
        if reason == "muted":
            return {"ok": False, "error": "MUTED", "muted": True, "reason": reason}
        if not pcm:
            return {"ok": False, "error": "NO_SPEECH", "reason": reason,
                    "hint": "没有听到有效语音；确认麦克风权限与输入设备"}
        text = session.transcribe(pcm)
        if not execute:
            return {"ok": True, "transcript": text, "matched": False, "needs_model": True,
                    "capture_reason": reason}
        out = dispatch_transcript(cu, text, allow_risky=allow_risky)
        out.setdefault("capture_reason", reason)
        return out
    finally:
        if own:
            session.close()


__all__ = ["VoiceSession", "dispatch_transcript", "listen_once"]
