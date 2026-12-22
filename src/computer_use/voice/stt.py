"""语音转写客户端：支持 macOS 系统 Speech 框架与 OpenAI 兼容转写接口。

配置来自用户目录中的 ``computer-use-mcp.conf``，同名环境变量可以覆盖文件，
也可以是构造参数：

* ``COMPUTER_USE_STT_BASE_URL`` —— 默认 ``http://127.0.0.1:8178/v1``（opensky 用的
  whisper.cpp server 端口；freefall 也讲同一套 ``/v1/audio/transcriptions`` 协议）
* ``COMPUTER_USE_STT_API_KEY`` —— 可选；本地服务不填，云端第三方接口按需填
* ``COMPUTER_USE_STT_MODEL`` —— 默认 ``whisper-1``
* ``COMPUTER_USE_STT_LANGUAGE`` —— 可选，如 ``zh``；不填由服务端自动识别
* ``COMPUTER_USE_STT_PROVIDER`` —— ``api``（默认）、``macos_native`` 或 ``auto``；
  ``macos_native`` 在 macOS 上使用 Speech.framework，失败时回退到 API；``auto``
  在 macOS 且 Speech 可用时优先原生，其他平台使用 API
"""

from __future__ import annotations

import json
import socket
import struct
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from ..plugin_config import ConfigError, load_config

DEFAULT_BASE_URL = "http://127.0.0.1:8178/v1"
STT_PROVIDERS = ("api", "macos_native", "auto")


def normalize_provider(value: str) -> str:
    provider = (value or "api").strip().lower()
    if provider not in STT_PROVIDERS:
        raise ConfigError(
            f"不支持的 STT provider：{provider}",
            "COMPUTER_USE_STT_PROVIDER 只能是 api、macos_native 或 auto",
        )
    return provider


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
    provider: str = "api"
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    model: str = "whisper-1"
    language: str = ""
    timeout_s: float = 30.0

    @classmethod
    def from_env(
        cls,
        *,
        provider: str | None = None,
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
            provider=normalize_provider(pick(provider, "COMPUTER_USE_STT_PROVIDER", "api")),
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
            "provider": self.provider,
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
    """转写客户端：按 provider 选择 macOS Speech 或 OpenAI 兼容接口。"""

    def __init__(self, config: SttConfig | None = None) -> None:
        self.config = config or SttConfig.from_env()
        self._native = None
        self.last_provider: str | None = None

    def _effective_provider(self) -> str:
        provider = (self.config.provider or "api").strip().lower()
        if provider not in STT_PROVIDERS:
            raise SttError(
                f"不支持的 STT provider：{provider}",
                "COMPUTER_USE_STT_PROVIDER 只能是 api、macos_native 或 auto",
            )
        if provider == "auto":
            from . import macos_speech

            return "macos_native" if macos_speech.available() else "api"
        return provider

    def warm_up(self) -> None:
        """原生识别可提前触发系统授权；失败不阻止后续转写走 API 回退。"""
        if self._effective_provider() != "macos_native":
            return
        try:
            self._native_client().warm_up()
        except SttError:
            pass

    def effective_provider(self) -> str:
        """当前配置下实际会优先使用的 provider（不发起转写）。"""
        return self._effective_provider()

    def _native_client(self):
        if self._native is None:
            from .macos_speech import MacOSSpeechClient

            self._native = MacOSSpeechClient(timeout_s=self.config.timeout_s)
        return self._native

    def transcribe(self, pcm: bytes, sample_rate: int = 16000,
                   language: str | None = None) -> str:
        if not pcm:
            return ""
        provider = self._effective_provider()
        if provider == "api":
            text = self._transcribe_api(pcm, sample_rate, language)
            self.last_provider = "api"
            return text
        native_language = language or self.config.language or None
        native_error: SttError | None = None
        try:
            text = self._native_client().transcribe(pcm, sample_rate, native_language)
            self.last_provider = "macos_native"
            return text
        except SttError as exc:
            native_error = exc
        try:
            text = self._transcribe_api(pcm, sample_rate, language)
            self.last_provider = "api_fallback"
            return text
        except SttError as api_error:
            raise SttError(
                f"macOS Speech 转写失败：{native_error}；API 回退也失败：{api_error}",
                getattr(native_error, "hint", None)
                or getattr(api_error, "hint", None),
            ) from api_error

    def _transcribe_api(self, pcm: bytes, sample_rate: int = 16000,
                        language: str | None = None) -> str:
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


__all__ = [
    "DEFAULT_BASE_URL",
    "STT_PROVIDERS",
    "SttConfig",
    "SttError",
    "TranscriptionClient",
    "normalize_provider",
    "pcm16_to_wav",
]
