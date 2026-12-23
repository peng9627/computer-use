"""文本朗读（TTS）：系统语音与 OpenAI 兼容语音接口。

provider 来自 ``computer-use-mcp.conf`` 或同名环境变量：

* ``system``（默认）—— macOS ``say`` / Windows ``System.Speech``，不消耗 token；
* ``api`` —— ``POST {COMPUTER_USE_TTS_BASE_URL}/audio/speech``，返回 WAV 后本机播放；
* ``auto`` —— 优先系统 TTS，失败时回退 API（用户点“打断朗读”后不回退）。

API 设置：``COMPUTER_USE_TTS_BASE_URL``（默认 https://api.openai.com/v1）、
``COMPUTER_USE_TTS_API_KEY``、``COMPUTER_USE_TTS_MODEL``（默认 tts-1）、
``COMPUTER_USE_TTS_API_VOICE``（默认 alloy）。系统音色是 ``COMPUTER_USE_TTS_VOICE``；
provider=api 且未设 API_VOICE 时，VOICE 也作为 API 音色。

朗读中轮询 echo.interrupted_since：悬浮面板点“打断朗读”时立即终止播放进程。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace

from ..plugin_config import ConfigError, load_config
from . import echo

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "tts-1"
DEFAULT_API_VOICE = "alloy"
TTS_PROVIDERS = ("system", "api", "auto")


def normalize_provider(value: str) -> str:
    provider = (value or "system").strip().lower() or "system"
    if provider not in TTS_PROVIDERS:
        raise ConfigError(
            f"不支持的 TTS provider：{provider}",
            "COMPUTER_USE_TTS_PROVIDER 只能是 system、api 或 auto",
        )
    return provider


@dataclass(frozen=True)
class TtsConfig:
    provider: str = "system"
    voice: str = ""
    api_voice: str = ""
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    model: str = DEFAULT_MODEL
    timeout_s: float = 30.0

    @classmethod
    def from_env(
        cls,
        *,
        provider: str | None = None,
        voice: str | None = None,
        api_voice: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout_s: float | None = None,
    ) -> "TtsConfig":
        settings = load_config()

        def pick(value: str | None, env: str, default: str) -> str:
            if value is not None:
                return value
            return settings.get(env, default)

        return cls(
            provider=normalize_provider(pick(provider, "COMPUTER_USE_TTS_PROVIDER", "system")),
            voice=pick(voice, "COMPUTER_USE_TTS_VOICE", "").strip(),
            api_voice=pick(api_voice, "COMPUTER_USE_TTS_API_VOICE", "").strip(),
            base_url=pick(base_url, "COMPUTER_USE_TTS_BASE_URL", DEFAULT_BASE_URL).strip()
            or DEFAULT_BASE_URL,
            api_key=pick(api_key, "COMPUTER_USE_TTS_API_KEY", ""),
            model=pick(model, "COMPUTER_USE_TTS_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
            timeout_s=30.0 if timeout_s is None else float(timeout_s),
        )

    def effective_api_voice(self) -> str:
        if self.api_voice:
            return self.api_voice
        if self.provider == "api" and self.voice:
            return self.voice
        return DEFAULT_API_VOICE

    def public_dict(self) -> dict[str, object]:
        if self.provider == "api":
            voice = self.effective_api_voice()
        else:
            voice = self.voice or "system-default"
        return {
            "engine": self.provider,
            "provider": self.provider,
            "voice": voice,
            "api_voice": self.effective_api_voice(),
            "base_url": self.base_url,
            "model": self.model,
            "api_key_set": bool(self.api_key),
        }


_INTERRUPT_POLL_SECONDS = 0.05
_SPEAK_TIMEOUT_SECONDS = 60.0

last_error: str = ""
last_error_hint: str = ""


def _stop_process(proc: subprocess.Popen) -> None:
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=1.0)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        return
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _run_until_done(
    cmd: list[str],
    *,
    started: float,
    env: dict[str, str] | None = None,
) -> bool:
    """运行朗读进程；started 之后收到打断请求就立刻终止它。"""
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
    except OSError:
        return False
    deadline = time.time() + _SPEAK_TIMEOUT_SECONDS
    try:
        while True:
            code = proc.poll()
            if code is not None:
                return code == 0
            if echo.interrupted_since(started) or time.time() >= deadline:
                _stop_process(proc)
                return False
            time.sleep(_INTERRUPT_POLL_SECONDS)
    finally:
        if proc.poll() is None:
            _stop_process(proc)


def _speak_system(content: str, config: TtsConfig, started: float) -> bool:
    """用系统 TTS 朗读；正常完成返回 True。"""
    global last_error, last_error_hint
    voice = (config.voice or "").strip() or None
    try:
        if sys.platform == "darwin":
            exe = shutil.which("say")
            if not exe:
                last_error = "找不到 macOS 的 say 命令"
                last_error_hint = (
                    "确认系统自带的 /usr/bin/say 可用，"
                    "或把 COMPUTER_USE_TTS_PROVIDER 设为 api"
                )
                return False
            cmd = [exe] + (["-v", voice] if voice else []) + [content]
            ok = _run_until_done(cmd, started=started)
            if not ok and not last_error and not echo.interrupted_since(started):
                last_error = "系统 TTS（say）朗读失败"
                last_error_hint = (
                    "检查 COMPUTER_USE_TTS_VOICE 是否是有效的系统音色"
                    "（say -v '?' 可查看）"
                )
            return ok
        if sys.platform == "win32":
            ps = shutil.which("powershell") or shutil.which("pwsh")
            if not ps:
                last_error = "找不到 PowerShell，无法调用 System.Speech"
                last_error_hint = (
                    "确认 Windows PowerShell 可用，"
                    "或把 COMPUTER_USE_TTS_PROVIDER 设为 api"
                )
                return False
            script = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "$n = [Environment]::GetEnvironmentVariable('COMPUTER_USE_SAY_VOICE'); "
                "if ($n) { $s.SelectVoice($n) }; "
                "$t = [Environment]::GetEnvironmentVariable('COMPUTER_USE_SAY_TEXT'); "
                "if ($t) { $s.Speak($t) }"
            )
            # 文本走环境变量，避免把用户内容拼进 PowerShell 脚本被解释。
            env = dict(os.environ, COMPUTER_USE_SAY_TEXT=content)
            if voice:
                env["COMPUTER_USE_SAY_VOICE"] = voice
            else:
                env.pop("COMPUTER_USE_SAY_VOICE", None)
            ok = _run_until_done(
                [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                started=started,
                env=env,
            )
            if not ok and not last_error and not echo.interrupted_since(started):
                last_error = "系统 TTS（System.Speech）朗读失败"
                last_error_hint = "检查 COMPUTER_USE_TTS_VOICE 是否是有效的系统音色名"
            return ok
        last_error = f"当前平台（{sys.platform}）不支持系统 TTS"
        last_error_hint = (
            "macOS 使用 say，Windows 使用 System.Speech；"
            "其他平台请把 COMPUTER_USE_TTS_PROVIDER 设为 api"
        )
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        last_error = f"系统 TTS 启动失败：{exc}"
        last_error_hint = "确认系统 TTS 命令可用，或把 COMPUTER_USE_TTS_PROVIDER 设为 api"
        return False


def _play_audio(audio: bytes, *, started: float) -> bool:
    """把 API 返回的 WAV 写到临时文件并用系统播放器朗读，结束后删除。"""
    global last_error, last_error_hint
    fd = -1
    path = ""
    try:
        fd, path = tempfile.mkstemp(prefix="computer-use-tts-", suffix=".wav")
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(audio)
        if sys.platform == "darwin":
            exe = shutil.which("afplay")
            if not exe:
                last_error = "找不到 macOS 的 afplay，无法播放 API TTS 音频"
                last_error_hint = "确认系统自带的 /usr/bin/afplay 可用"
                return False
            return _run_until_done([exe, path], started=started)
        if sys.platform == "win32":
            ps = shutil.which("powershell") or shutil.which("pwsh")
            if not ps:
                last_error = "找不到 PowerShell，无法播放 API TTS 音频"
                last_error_hint = "Windows 需要 PowerShell 的 System.Media.SoundPlayer"
                return False
            script = (
                "Add-Type -AssemblyName System.Media; "
                "$p = New-Object System.Media.SoundPlayer $env:COMPUTER_USE_TTS_FILE; "
                "$p.PlaySync(); $p.Dispose()"
            )
            env = dict(os.environ, COMPUTER_USE_TTS_FILE=path)
            return _run_until_done(
                [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                started=started,
                env=env,
            )
        last_error = f"当前平台（{sys.platform}）不支持 API TTS 音频播放"
        last_error_hint = (
            "API TTS 音频播放目前支持 macOS（afplay）和 Windows（PowerShell SoundPlayer）"
        )
        return False
    except OSError as exc:
        last_error = f"写入或播放 TTS 临时音频失败：{exc}"
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


def _speak_api(content: str, config: TtsConfig, started: float) -> bool:
    """调用 OpenAI 兼容 POST /audio/speech 并播放返回的音频。"""
    global last_error, last_error_hint
    if echo.interrupted_since(started):
        return False
    payload = json.dumps(
        {
            "model": config.model,
            "input": content,
            "voice": config.effective_api_voice(),
            "response_format": "wav",
        },
        ensure_ascii=False,
    ).encode("utf-8")
    url = config.base_url.rstrip("/") + "/audio/speech"
    request = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "audio/wav, */*"},
    )
    if config.api_key:
        request.add_header("Authorization", f"Bearer {config.api_key}")
    try:
        with urllib.request.urlopen(request, timeout=config.timeout_s) as response:
            audio = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(300).decode("utf-8", "replace").strip()
        except Exception:  # noqa: BLE001 - 读错误正文失败不应盖住状态码
            pass
        last_error = f"TTS 服务返回 HTTP {exc.code}" + (f"：{detail}" if detail else "")
        if exc.code in (401, 403):
            last_error_hint = (
                "检查 COMPUTER_USE_TTS_API_KEY 是否有效，"
                "以及它是否属于 COMPUTER_USE_TTS_BASE_URL 对应的服务"
            )
        elif exc.code == 404:
            last_error_hint = (
                "检查 COMPUTER_USE_TTS_BASE_URL 是否指向支持 OpenAI 兼容 "
                "/audio/speech 的地址（通常带 /v1）"
            )
        else:
            last_error_hint = (
                "检查 COMPUTER_USE_TTS_MODEL、COMPUTER_USE_TTS_API_VOICE 与服务配额"
            )
        return False
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        last_error = f"连不上 TTS 服务 {config.base_url}：{exc}"
        last_error_hint = (
            "确认 TTS 服务已启动，并检查 COMPUTER_USE_TTS_BASE_URL 与 "
            "COMPUTER_USE_TTS_API_KEY"
        )
        return False
    if not audio:
        last_error = "TTS 服务返回了空音频"
        last_error_hint = "确认服务实现了 OpenAI 兼容的 POST /audio/speech（response_format=wav）"
        return False
    if echo.interrupted_since(started):
        return False
    ok = _play_audio(audio, started=started)
    if not ok and not last_error and not echo.interrupted_since(started):
        last_error = "API TTS 音频播放失败"
    return ok


def speak(
    text: str,
    *,
    voice: str | None = None,
    config: TtsConfig | None = None,
) -> bool:
    """按 provider 朗读一段文字；失败或被用户打断返回 False，不抛异常。"""
    global last_error, last_error_hint
    last_error = ""
    last_error_hint = ""
    content = text.strip()
    if not content:
        return False
    if config is None:
        try:
            config = TtsConfig.from_env(voice=voice)
        except ConfigError:
            config = TtsConfig(voice=(voice or "").strip())
    elif voice is not None:
        config = replace(config, voice=voice.strip())
    provider = (config.provider or "system").strip().lower()
    if provider not in TTS_PROVIDERS:
        last_error = f"不支持的 TTS provider：{provider}"
        last_error_hint = "COMPUTER_USE_TTS_PROVIDER 只能是 system、api 或 auto"
        return False
    # API 请求（timeout_s）可能先于播放发生，保证静音窗口覆盖整个等待与播放过程。
    max_seconds = None if provider == "system" else max(
        5.0, config.timeout_s
    ) + 2 * _SPEAK_TIMEOUT_SECONDS + 5.0
    # 朗读全程写入跨进程静音窗口，让后台连续监听暂停采集、丢弃当前这句。
    with echo.speaking(max_seconds=max_seconds) as started:
        if provider == "api":
            ok = _speak_api(content, config, started)
        elif provider == "auto":
            ok = _speak_system(content, config, started)
            if not ok and not echo.interrupted_since(started):
                ok = _speak_api(content, config, started)
        else:
            ok = _speak_system(content, config, started)
    if ok:
        last_error = ""
        last_error_hint = ""
    return ok


__all__ = [
    "DEFAULT_API_VOICE",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "TTS_PROVIDERS",
    "TtsConfig",
    "normalize_provider",
    "speak",
]
