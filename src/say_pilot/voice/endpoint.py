"""语音端点检测：能量阈值 + 自适应底噪，纯逻辑不碰系统 API。

参考 freefall（MIT）的端点与「停顿处提前转写」思路、opensky（MIT）的 20ms 块
与静音判定：

* 说话中停顿 ``pause_ms`` 就发一次 ``pause`` 事件，上层可以拿已有音频提前转写，
  不必等用户说完再从头跑一遍识别。
* 结尾静音达到 ``end_silence_ms`` 才算说完；时长不足 ``min_speech_ms`` 的短促声音
  （咳嗽、敲键盘）丢弃，不触发请求。
* 持续出现的稳定背景噪声（风扇、空调）会在 ``noise_escape_ms`` 后结束请求，
  避免「只有背景音却永远在听」。
* 无论怎样都有 ``max_ms`` 硬上限。
"""

from __future__ import annotations

import math
import struct
from collections import deque
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class EndpointEvent:
    kind: Literal["speech_start", "pause", "end"]
    reason: str | None = None
    pcm: bytes | None = None


class EndpointDetector:
    def __init__(
        self,
        sample_rate: int = 16000,
        frame_ms: int = 20,
        *,
        speech_db: float = -46.0,
        margin_db: float = 12.0,
        end_silence_ms: int = 800,
        pause_ms: int = 300,
        min_speech_ms: int = 200,
        max_ms: int = 15000,
        pre_roll_ms: int = 240,
        noise_escape_ms: int = 1200,
        steady_db: float = 2.0,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.speech_db = speech_db
        self.margin_db = margin_db
        self.end_silence_ms = end_silence_ms
        self.pause_ms = pause_ms
        self.min_speech_ms = min_speech_ms
        self.max_ms = max_ms
        self.noise_escape_ms = noise_escape_ms
        self.steady_db = steady_db
        self._frame_bytes = sample_rate * frame_ms // 1000 * 2
        self._pre = deque(maxlen=max(1, pre_roll_ms // frame_ms))
        #: 最近 noise_escape_ms 的音量；整段极差 ≤ steady_db 才判稳态背景声，
        #: 人声在同样窗口里几乎一定会起伏超过 2 dB，不会被误杀。
        self._levels: deque[float] = deque(
            maxlen=max(1, noise_escape_ms // frame_ms) if noise_escape_ms > 0 else 1
        )
        self._reset_state()

    # -- 状态 ---------------------------------------------------------------

    def _reset_state(self) -> None:
        self._carry = b""
        self._buf = bytearray()
        self._active = False
        self._voiced_ms = 0
        self._silence_ms = 0
        self._elapsed_ms = 0
        self._pause_sent = False
        self._levels.clear()
        self.noise_floor_db = -60.0

    def reset(self) -> None:
        self._reset_state()
        self._pre.clear()

    @property
    def active(self) -> bool:
        return self._active

    @property
    def elapsed_ms(self) -> int:
        return self._elapsed_ms

    # -- 能量 ---------------------------------------------------------------

    def _level(self, frame: bytes) -> float:
        count = len(frame) // 2
        if count == 0:
            return -120.0
        samples = struct.unpack(f"<{count}h", frame)
        power = sum(s * s for s in samples) / count
        rms = math.sqrt(power) / 32768.0
        return 20.0 * math.log10(max(rms, 1e-9))

    def _threshold(self) -> float:
        return max(self.speech_db, self.noise_floor_db + self.margin_db)

    # -- 主循环 -------------------------------------------------------------

    def feed(self, chunk: bytes) -> list[EndpointEvent]:
        """喂入任意长度的 PCM16 单声道块，返回本次产生的事件。"""
        events: list[EndpointEvent] = []
        data = self._carry + chunk if self._carry else chunk
        size = self._frame_bytes
        offset = 0
        while len(data) - offset >= size:
            frame = data[offset:offset + size]
            offset += size
            events.extend(self._feed_frame(frame))
        self._carry = data[offset:]
        return events

    def flush(self) -> list[EndpointEvent]:
        """强制结束（松开按键 / 停止听）。无有效语音则直接丢弃。"""
        if not self._active or self._voiced_ms < self.min_speech_ms:
            self._reset_state()
            return []
        return [self._end("flush")]

    def _end(self, reason: str) -> EndpointEvent:
        pcm = bytes(self._buf)
        self._reset_state()
        self._pre.clear()
        return EndpointEvent("end", reason=reason, pcm=pcm)

    def _feed_frame(self, frame: bytes) -> list[EndpointEvent]:
        events: list[EndpointEvent] = []
        level = self._level(frame)
        voiced = level > self._threshold()

        if not self._active:
            if not voiced:
                # 只在无人说话时学习底噪：说话时更新会把阈值追着人声抬高。
                self.noise_floor_db += 0.05 * (max(-80.0, level) - self.noise_floor_db)
                self._pre.append(frame)
                return events
            self._active = True
            self._buf = bytearray(b"".join(self._pre))
            self._pre.clear()
            events.append(EndpointEvent("speech_start"))

        self._buf.extend(frame)
        self._elapsed_ms += self.frame_ms

        if voiced:
            self._voiced_ms += self.frame_ms
            self._silence_ms = 0
            self._pause_sent = False
        else:
            self._silence_ms += self.frame_ms

        # 稳态噪声逃逸：满窗且整窗音量极差 ≤ steady_db 才判成背景声。
        if self.noise_escape_ms > 0:
            self._levels.append(level)
            full = len(self._levels) == self._levels.maxlen
            if (full and max(self._levels) - min(self._levels) <= self.steady_db
                    and self._voiced_ms >= self.min_speech_ms):
                return events + [self._end("noise")]

        if self._elapsed_ms >= self.max_ms:
            if self._voiced_ms >= self.min_speech_ms:
                return events + [self._end("max_duration")]
            self._reset_state()
            return events

        if not self._pause_sent and self._silence_ms >= self.pause_ms and self._voiced_ms >= self.min_speech_ms:
            self._pause_sent = True
            events.append(EndpointEvent("pause", pcm=bytes(self._buf)))

        if self._silence_ms >= self.end_silence_ms:
            if self._voiced_ms >= self.min_speech_ms:
                events.append(self._end("silence"))
            else:
                # 不足最短语音：当作噪声丢弃，回到待机（预录帧保留最近一段）。
                self._reset_state()
            return events

        return events

    def utterance_pcm(self) -> bytes:
        """当前已录到的语音（含预卷），供 pause 时提前转写。"""
        return bytes(self._buf) if self._active else b""


__all__ = ["EndpointDetector", "EndpointEvent"]
