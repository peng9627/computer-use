"""语音输入：采集 → 能量端点检测 → 转写 → 本地快命令 / 交给模型。"""

from .endpoint import EndpointDetector, EndpointEvent
from .stt import SttConfig, SttError, TranscriptionClient, pcm16_to_wav

__all__ = [
    "EndpointDetector",
    "EndpointEvent",
    "SttConfig",
    "SttError",
    "TranscriptionClient",
    "pcm16_to_wav",
]
