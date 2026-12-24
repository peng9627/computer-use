"""麦克风采集与 WAV 读取。

实时录音用可选依赖 ``sounddevice``（macOS 走 CoreAudio、Windows 走 WASAPI，
同一份代码）；没装或没有麦克风时仍可用 ``--file`` 转写现成 WAV。
"""

from __future__ import annotations

import array
import queue
import time
import wave
from itertools import count
from threading import Event, Thread
from typing import Callable

from .endpoint import CONTINUOUS_END_SILENCE_MS, EndpointDetector

DEFAULT_SAMPLE_RATE = 16000
MAX_PENDING_UTTERANCES = 8
_INSTALL_HINT = "pip install 'say-pilot[voice]'（或 pip install sounddevice）"


class MicError(RuntimeError):
    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


def sounddevice_available() -> bool:
    try:
        import sounddevice as sd
    except Exception:  # noqa: BLE001 - 缺动态库与没安装同样处理
        return False
    return getattr(sd, "RawInputStream", None) is not None


def list_input_devices() -> list[dict[str, object]]:
    try:
        import sounddevice as sd
    except Exception as e:  # noqa: BLE001
        raise MicError("未安装 sounddevice，无法实时录音", _INSTALL_HINT) from e
    out: list[dict[str, object]] = []
    for index, dev in enumerate(sd.query_devices()):
        if int(dev.get("max_input_channels", 0)) > 0:
            out.append({
                "index": index,
                "name": dev.get("name"),
                "channels": dev.get("max_input_channels"),
                "default_samplerate": dev.get("default_samplerate"),
            })
    return out


def record_utterance(
    detector: EndpointDetector | None = None,
    *,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    device: int | str | None = None,
    on_pause: Callable[[bytes], None] | None = None,
    stop_event: Event | None = None,
    should_pause: Callable[[], bool] | None = None,
    on_utterance: Callable[[bytes, str], None] | None = None,
) -> tuple[bytes, str]:
    """录一句话直到端点检测结束，返回 ``(pcm, reason)``。

    Ctrl+C 视为「手动结束」：已说的部分照常返回（reason="flush"）。
    ``stop_event`` 被置位时立即关闭输入流并返回 ``cancelled``，不提交这次录音。
    ``should_pause`` 返回 True 表示本机正在朗读（TTS 回声窗口）：开口前等待它结束，
    录音过程中命中则丢弃这段并返回 ``muted``。
    提供 ``on_utterance`` 时保持同一输入流，每句完成后回调，单句上限从开口时计算。
    """
    if stop_event is not None and stop_event.is_set():
        return b"", "cancelled"
    while should_pause is not None and should_pause():
        if stop_event is not None:
            if stop_event.wait(0.05):
                return b"", "cancelled"
        else:
            time.sleep(0.05)
    try:
        import sounddevice as sd
    except Exception as e:  # noqa: BLE001
        raise MicError("未安装 sounddevice，无法实时录音", _INSTALL_HINT) from e

    det = detector or EndpointDetector(sample_rate)
    block = sample_rate * det.frame_ms // 1000
    try:
        stream = sd.RawInputStream(
            samplerate=sample_rate, blocksize=block, channels=1,
            dtype="int16", device=device,
        )
    except Exception as e:  # noqa: BLE001 - PortAudio 错误类型随平台不同
        raise MicError(
            f"打开麦克风失败：{e}",
            "确认系统设置里已允许麦克风；可用 `python -m say_pilot.voice devices` 查看设备",
        ) from e

    try:
        with stream:
            max_frames = max(1, det.max_ms // det.frame_ms)
            frames = count() if on_utterance is not None else range(max_frames)
            for _ in frames:
                if stop_event is not None and stop_event.is_set():
                    return b"", "cancelled"
                if should_pause is not None and should_pause():
                    return b"", "muted"
                data, _overflowed = stream.read(block)
                if stop_event is not None and stop_event.is_set():
                    return b"", "cancelled"
                if should_pause is not None and should_pause():
                    return b"", "muted"
                for event in det.feed(bytes(data)):
                    if event.kind == "pause" and on_pause is not None:
                        on_pause(event.pcm or det.utterance_pcm())
                    elif event.kind == "end":
                        if on_utterance is None:
                            return event.pcm or b"", event.reason or "silence"
                        on_utterance(event.pcm or b"", event.reason or "silence")
            events = det.flush()
            if events:
                return events[0].pcm or b"", "max_duration"
            return b"", "no_speech"
    except KeyboardInterrupt:
        events = det.flush()
        if events:
            return events[0].pcm or b"", "flush"
        return b"", "cancelled"


class ContinuousRecorder:
    """普通录音在独立线程持续读麦克风，转写或投递上一句时也能接收下一句。"""

    def __init__(
        self, *, max_ms: int, should_pause: Callable[[], bool], stop_event: Event,
        sample_rate: int = DEFAULT_SAMPLE_RATE, device: int | str | None = None,
    ) -> None:
        self._stop = stop_event
        self._items: queue.Queue[tuple[bytes, str]] = queue.Queue(maxsize=MAX_PENDING_UTTERANCES)
        self._error: MicError | None = None
        self._thread = Thread(
            target=self._read, args=(sample_rate, max_ms, device, should_pause),
            name="say-pilot-mic", daemon=True,
        )
        self._thread.start()

    def _submit(self, pcm: bytes, reason: str) -> None:
        try:
            self._items.put_nowait((pcm, reason))
        except queue.Full:
            raise MicError("待转写语音过多，已暂停录音", "检查转写服务响应速度后重新监听") from None

    def _read(
        self, sample_rate: int, max_ms: int, device: int | str | None,
        should_pause: Callable[[], bool],
    ) -> None:
        try:
            while not self._stop.is_set():
                detector = EndpointDetector(
                    sample_rate, max_ms=max_ms, end_silence_ms=CONTINUOUS_END_SILENCE_MS,
                )
                pcm, reason = record_utterance(
                    detector, sample_rate=sample_rate, device=device, stop_event=self._stop,
                    should_pause=should_pause, on_utterance=self._submit,
                )
                if reason == "cancelled":
                    return
                if pcm and reason != "muted":
                    self._submit(pcm, reason)
        except MicError as exc:
            self._error = exc
        except Exception as exc:  # noqa: BLE001 - 将底层设备读取错误交还监听主循环
            self._error = MicError(f"读取麦克风失败：{exc}")

    def next_utterance(self, timeout: float = 0.25) -> tuple[bytes, str] | None:
        if self._error is not None and self._items.full():
            raise self._error
        try:
            return self._items.get(timeout=timeout)
        except queue.Empty:
            if self._error is not None:
                raise self._error
            if not self._thread.is_alive():
                return b"", "cancelled"
            return None

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=1.0)


def read_wav(path: str) -> tuple[bytes, int]:
    """读单声道 16-bit PCM WAV，返回 ``(pcm, rate)``。"""
    try:
        with wave.open(path, "rb") as w:
            if w.getnchannels() != 1:
                raise MicError("只支持单声道 WAV", "用 ffmpeg 转成 -ac 1 -ar 16000 -sample_fmt s16")
            if w.getsampwidth() != 2:
                raise MicError("只支持 16-bit PCM WAV", "用 ffmpeg 转成 -ac 1 -ar 16000 -sample_fmt s16")
            rate = w.getframerate()
            return w.readframes(w.getnframes()), rate
    except MicError:
        raise
    except (wave.Error, OSError) as e:
        raise MicError(f"读取 WAV 失败：{e}") from e


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """线性插值重采样（仅用于把任意 WAV 对齐到 16k 转写）；同采样率原样返回。"""
    if src_rate == dst_rate or not pcm:
        return pcm
    usable = len(pcm) - len(pcm) % 2
    samples = array.array("h")
    samples.frombytes(pcm[:usable])
    if not samples:
        return b""
    out_len = max(1, round(len(samples) * dst_rate / src_rate))
    out = array.array("h", [0]) * out_len
    step = src_rate / dst_rate
    last = len(samples) - 1
    for i in range(out_len):
        pos = i * step
        left = min(int(pos), last)
        right = min(left + 1, last)
        frac = pos - int(pos)
        out[i] = int(samples[left] * (1.0 - frac) + samples[right] * frac)
    return out.tobytes()


__all__ = [
    "ContinuousRecorder",
    "DEFAULT_SAMPLE_RATE",
    "MicError",
    "list_input_devices",
    "read_wav",
    "record_utterance",
    "resample_pcm16",
    "sounddevice_available",
]
