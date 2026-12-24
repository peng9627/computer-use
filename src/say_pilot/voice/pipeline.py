"""语音会话：停顿处提前转写，说完若没有新语音就复用那份结果。

这是 freefall ``audio/early.py`` 的核心思路：用户「说完」比「松开按键 / 端点静音
到点」早几百毫秒，这段等待不该再叠加一次转写。说话中途停顿触发一次后台转写；
全双工由采集端把结果绑定到本句，停顿后只有静音才复用。
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, Lock

from . import barge_in, echo
from .capture import ContinuousRecorder
from .endpoint import EndpointDetector, EndpointEvent
from .stt import TranscriptionClient, clean_transcript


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
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="say-pilot-stt")
        self._early_slot = Lock()
        self._early: tuple[bytes, Future[str]] | None = None
        self._recorder: ContinuousRecorder | None = None
        warm_up = getattr(self.stt, "warm_up", None)
        if callable(warm_up):
            warm_up()

    def new_detector(self, *, max_ms: int = 15000) -> EndpointDetector:
        self._early = None
        return EndpointDetector(self.sample_rate, max_ms=max_ms, on_end=self._finish_recording)

    def next_recording(
        self, *, max_seconds: float, device: int | str | None, stop_event: Event,
    ) -> tuple[bytes, str] | None:
        """普通录音回退时复用输入流，直到当前连续监听会话关闭。"""
        if self._recorder is None:
            self._recorder = ContinuousRecorder(
                max_ms=int(max_seconds * 1000), sample_rate=self.sample_rate,
                device=device, stop_event=stop_event, should_pause=echo.is_speaking,
            )
        return self._recorder.next_utterance()

    def _finish_recording(self, event: EndpointEvent) -> None:
        # 同步录音返回完整音频。仅在停顿后没有续说时，把缓存绑定到含尾部静音的本句。
        cached = self._early
        self._early = None
        if cached and event.reuse_pause and event.pcm and event.pcm.startswith(cached[0]):
            self._early = (event.pcm, cached[1])

    def prepare(self, pcm: bytes) -> Future[str] | None:
        if not self.early or not pcm:
            return None
        # 串行识别器上一个提前任务未结束时不再排队，避免最终一句等一串过期结果。
        if not self._early_slot.acquire(blocking=False):
            return None
        try:
            future = self._pool.submit(
                self.stt.transcribe, pcm, self.sample_rate, self.language
            )
        except RuntimeError:
            self._early_slot.release()
            return None
        future.add_done_callback(lambda _future: self._early_slot.release())
        return future

    def on_pause(self, pcm: bytes) -> None:
        """单次同步录音沿用本地缓存，严格比对完整音频。"""
        if self._early is not None:
            self._early[1].cancel()
        future = self.prepare(pcm)
        self._early = (pcm, future) if future is not None else None

    def transcribe(self, pcm: bytes, *, early: Future[str] | None = None) -> str:
        cached = self._early
        self._early = None
        if early is None and cached is not None and cached[0] == pcm:
            early = cached[1]
        if early is not None:
            try:
                return clean_transcript(early.result())
            except Exception:  # noqa: BLE001 - 提前转写失败要回退到完整转写
                pass
        return clean_transcript(self.stt.transcribe(pcm, self.sample_rate, self.language))

    def close(self) -> None:
        if self._recorder is not None:
            self._recorder.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)


def dispatch_transcript(cu, text: str, *, allow_risky: bool = False) -> dict:
    """把一句话交给本地快命令；未命中时标记 ``needs_model`` 让调用方交给模型。"""
    from ..types import SayPilotError

    text = clean_transcript(text)
    if not text:
        return {"transcript": text, "matched": False, "needs_model": False, "ok": False,
                "hint": "没有识别到语音内容"}
    try:
        out = cu.quick(text, allow_risky=allow_risky)
    except SayPilotError as e:
        return {"transcript": text, "matched": True, "ok": False, "error": str(e.code),
                "message": e.message, "hint": e.hint}
    result = dict(out)
    result["transcript"] = text
    if not out.get("matched"):
        result["needs_model"] = True
    return result


def process_pcm(
    cu,
    session: VoiceSession,
    pcm: bytes,
    *,
    reason: str = "silence",
    execute: bool = True,
    allow_risky: bool = False,
    session_key: str | None = None,
    release_barge_in: bool = True,
    generation: int | None = None,
    stop_event: Event | None = None,
) -> dict:
    """把已经采到的一句话转写并交给本地快命令；全双工与旧录音路径共用。"""
    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "error": "CANCELLED", "cancelled": True}
    version = barge_in.generation(session_key) if generation is None else generation
    if version != barge_in.generation(session_key):
        return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
    text = session.transcribe(pcm)
    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "error": "CANCELLED", "cancelled": True}
    if version != barge_in.generation(session_key):
        return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
    if text.strip() and release_barge_in:
        if not barge_in.release(session_key, generation=version):
            return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
    if not execute:
        return {
            "ok": True,
            "transcript": text,
            "matched": False,
            "needs_model": True,
            "capture_reason": reason,
        }
    with barge_in.task(session_key, expected=version, stop_event=stop_event):
        if barge_in.cancelled():
            return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
        out = dispatch_transcript(cu, text, allow_risky=allow_risky)
    out.setdefault("capture_reason", reason)
    return out


def listen_once(
    cu,
    *,
    session: VoiceSession | None = None,
    max_seconds: float = 15.0,
    device: int | str | None = None,
    execute: bool = True,
    allow_risky: bool = False,
    stop_event: Event | None = None,
    continuous: bool = False,
    session_key: str | None = None,
    release_barge_in: bool = True,
) -> dict:
    """录一句话并处理：转写 → 本地快命令（未命中则标记 needs_model）。"""
    from .capture import record_utterance

    own = session is None
    version = barge_in.generation(session_key)
    session = session or VoiceSession(TranscriptionClient())
    try:
        if continuous and stop_event is not None:
            recording = session.next_recording(
                max_seconds=max_seconds, device=device, stop_event=stop_event,
            )
            if stop_event.is_set():
                return {"ok": False, "error": "CANCELLED", "cancelled": True}
            if recording is None:
                return {"ok": False, "error": "NO_SPEECH"}
            pcm, reason = recording
        else:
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
        return process_pcm(
            cu, session, pcm, reason=reason, execute=execute, allow_risky=allow_risky,
            session_key=session_key, release_barge_in=release_barge_in,
            generation=version, stop_event=stop_event,
        )
    finally:
        if own:
            session.close()


__all__ = ["VoiceSession", "dispatch_transcript", "listen_once", "process_pcm"]
