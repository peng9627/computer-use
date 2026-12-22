"""麦克风采集与 WAV 读取。

实时录音用可选依赖 ``sounddevice``（macOS 走 CoreAudio、Windows 走 WASAPI，
同一份代码）；没装或没有麦克风时仍可用 ``--file`` 转写现成 WAV。
"""

from __future__ import annotations

import array
import time
import wave
from threading import Event
from typing import Callable

from .endpoint import EndpointDetector

DEFAULT_SAMPLE_RATE = 16000
_INSTALL_HINT = "pip install 'computer-use[voice]'（或 pip install sounddevice）"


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
) -> tuple[bytes, str]:
    """录一句话直到端点检测结束，返回 ``(pcm, reason)``。

    Ctrl+C 视为「手动结束」：已说的部分照常返回（reason="flush"）。
    ``stop_event`` 被置位时立即关闭输入流并返回 ``cancelled``，不提交这次录音。
    ``should_pause`` 返回 True 表示本机正在朗读（TTS 回声窗口）：开口前等待它结束，
    录音过程中命中则丢弃这段并返回 ``muted``。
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
            "确认系统设置里已允许麦克风；可用 `python -m computer_use.voice devices` 查看设备",
        ) from e

    try:
        with stream:
            max_frames = max(1, det.max_ms // det.frame_ms)
            for _ in range(max_frames):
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
                        return event.pcm or b"", event.reason or "silence"
            events = det.flush()
            if events:
                return events[0].pcm or b"", "max_duration"
            return b"", "no_speech"
    except KeyboardInterrupt:
        events = det.flush()
        if events:
            return events[0].pcm or b"", "flush"
        return b"", "cancelled"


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
    "DEFAULT_SAMPLE_RATE",
    "MicError",
    "list_input_devices",
    "read_wav",
    "record_utterance",
    "resample_pcm16",
    "sounddevice_available",
]
