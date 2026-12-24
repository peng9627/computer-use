"""仅供端点和插话单元测试检查的 PCM 数据。"""

import math
import struct


def voiced_frame(amp: float) -> bytes:
    # 用含谐波的周期波测试有声帧，单频波单独作为提示音反例。
    phases = (2 * math.pi * 220 * index / 16000 for index in range(320))
    return struct.pack("<320h", *(int(amp * (math.sin(phase) + 0.35 * math.sin(2 * phase)
                                             + 0.23 * math.sin(3 * phase))) for phase in phases))
