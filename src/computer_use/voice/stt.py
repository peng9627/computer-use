"""语音转写客户端：默认本地 whisper.cpp，也支持任意 OpenAI 兼容转写接口。

只用标准库（urllib），不新增依赖。配置来自用户目录中的
``computer-use-mcp.conf``，同名环境变量可以覆盖文件，也可以是构造参数：

* ``COMPUTER_USE_STT_BASE_URL`` —— 默认 ``http://127.0.0.1:8178/v1``（opensky 用的
  whisper.cpp server 端口；freefall 也讲同一套 ``/v1/audio/transcriptions`` 协议）
* ``COMPUTER_USE_STT_API_KEY`` —— 可选；本地服务不填，云端第三方接口按需填
* ``COMPUTER_USE_STT_MODEL`` —— 默认 ``whisper-1``
* ``COMPUTER_USE_STT_LANGUAGE`` —— 可选，如 ``zh``；不填由服务端自动识别
"""

from __future__ import annotations

import json
import socket
import struct
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from ..plugin_config import load_config

DEFAULT_BASE_URL = "http://127.0.0.1:8178/v1"


class SttError(RuntimeError):
    """转写失败；``hint`` 给用户可执行的下一步（不打印任何密钥）。"""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint


def pcm16_to_wav(pcm: bytes, sample_rate: int = 16000) -> bytes:
    """单声道 PCM16 → WAV 字节。"""
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(pcm), b"WAVE", b"fmt ",
        16, 1, 1, sample_rate, sample_rate * 2, 2, 16,
        b"data", len(pcm),
    )
    return header + pcm


@dataclass
class SttConfig:
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    model: str = "whisper-1"
    language: str = ""
    timeout_s: float = 30.0

    @classmethod
    def from_env(
        cls,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        language: str | None = None,
        timeout_s: float | None = None,
    ) -> "SttConfig":
        settings = load_config()

        def pick(value: str | None, env: str, default: str) -> str:
            if value is not None:
                return value
            return settings.get(env, default)

        return cls(
            base_url=pick(base_url, "COMPUTER_USE_STT_BASE_URL", DEFAULT_BASE_URL).strip()
            or DEFAULT_BASE_URL,
            api_key=pick(api_key, "COMPUTER_USE_STT_API_KEY", ""),
            model=pick(model, "COMPUTER_USE_STT_MODEL", "whisper-1") or "whisper-1",
            language=pick(language, "COMPUTER_USE_STT_LANGUAGE", ""),
            timeout_s=30.0 if timeout_s is None else timeout_s,
        )

    def public_dict(self) -> dict[str, object]:
        """可安全打印的配置：只说明有没有 key，不输出 key 本身。"""
        return {
            "base_url": self.base_url,
            "model": self.model,
            "language": self.language or "auto",
            "api_key_set": bool(self.api_key),
        }


def _multipart(boundary: str, fields: dict[str, str], filename: str,
               content: bytes, content_type: str) -> bytes:
    sep = boundary.encode()
    out: list[bytes] = []
    for name, value in fields.items():
        out.append(
            b"--" + sep + b"\r\n"
            + f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value.encode("utf-8") + b"\r\n"
        )
    out.append(
        b"--" + sep + b"\r\n"
        + f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode()
        + f"Content-Type: {content_type}\r\n\r\n".encode()
        + content + b"\r\n"
    )
    out.append(b"--" + sep + b"--\r\n")
    return b"".join(out)


class TranscriptionClient:
    """OpenAI 兼容的语音转写客户端（/audio/transcriptions）。"""

    def __init__(self, config: SttConfig | None = None) -> None:
        self.config = config or SttConfig.from_env()

    def transcribe(self, pcm: bytes, sample_rate: int = 16000,
                   language: str | None = None) -> str:
        if not pcm:
            return ""
        cfg = self.config
        url = cfg.base_url.rstrip("/") + "/audio/transcriptions"
        boundary = "----computeruse" + uuid.uuid4().hex
        fields = {"model": cfg.model, "response_format": "json", "temperature": "0"}
        lang = cfg.language if language is None else language
        if lang:
            fields["language"] = lang
        body = _multipart(boundary, fields, "audio.wav",
                          pcm16_to_wav(pcm, sample_rate), "audio/wav")
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "application/json",
            },
        )
        if cfg.api_key:
            request.add_header("Authorization", f"Bearer {cfg.api_key}")
        try:
            with urllib.request.urlopen(request, timeout=cfg.timeout_s) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read(300).decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001 - 读错误正文失败不应盖住状态码
                pass
            hint = "检查 COMPUTER_USE_STT_API_KEY 是否有效" if e.code in (401, 403) else (
                "检查 COMPUTER_USE_STT_BASE_URL 是否指向 whisper.cpp 或 OpenAI 兼容服务"
                if e.code == 404 else "检查转写服务的模型名与配额"
            )
            raise SttError(
                f"转写服务返回 HTTP {e.code}" + (f": {detail}" if detail else ""), hint
            ) from e
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise SttError(
                f"连不上转写服务 {cfg.base_url}：{e}",
                "本地模式先启动 whisper.cpp server（默认 127.0.0.1:8178）；"
                "云端或第三方接口设置 COMPUTER_USE_STT_BASE_URL / COMPUTER_USE_STT_API_KEY",
            ) from e
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise SttError("转写服务返回的不是 JSON", url) from e
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str):
            raise SttError("转写响应缺少 text 字段", "确认服务实现的是 OpenAI 兼容的 /audio/transcriptions")
        return text.strip()


__all__ = ["DEFAULT_BASE_URL", "SttConfig", "SttError", "TranscriptionClient", "pcm16_to_wav"]
