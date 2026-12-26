"""文本朗读（TTS）：系统语音与 OpenAI 兼容语音接口。

provider 来自 ``say-pilot.conf`` 或同名环境变量：

* ``system``（默认）—— macOS ``say`` / Windows ``System.Speech``，不消耗 token；
* ``api`` —— ``POST {SAY_PILOT_TTS_BASE_URL}/audio/speech``，返回 WAV 后本机播放；
* ``auto`` 优先系统 TTS，合成失败可回退 API，打断或已提交全双工播放时不重播。

API 设置：``SAY_PILOT_TTS_BASE_URL``（默认 https://api.openai.com/v1）、
``SAY_PILOT_TTS_API_KEY``、``SAY_PILOT_TTS_MODEL``（默认 tts-1）、
``SAY_PILOT_TTS_API_VOICE``（默认 alloy）。系统音色是 ``SAY_PILOT_TTS_VOICE``；
provider=api 且未设 API_VOICE 时，VOICE 也作为 API 音色。

按会话轮询打断请求，停止原生播放节点或系统播放器。
"""

from __future__ import annotations

import contextvars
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
from contextlib import contextmanager
from dataclasses import dataclass, replace
from collections.abc import Iterator
from pathlib import Path

from ..plugin_config import ConfigError, load_config
from . import echo, full_duplex, registry

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "tts-1"
DEFAULT_API_VOICE = "alloy"
TTS_PROVIDERS = ("system", "api", "auto")


def normalize_provider(value: str) -> str:
    provider = (value or "system").strip().lower() or "system"
    if provider not in TTS_PROVIDERS:
        raise ConfigError(
            f"不支持的 TTS provider：{provider}",
            "SAY_PILOT_TTS_PROVIDER 只能是 system、api 或 auto",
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
            provider=normalize_provider(pick(provider, "SAY_PILOT_TTS_PROVIDER", "system")),
            voice=pick(voice, "SAY_PILOT_TTS_VOICE", "").strip(),
            api_voice=pick(api_voice, "SAY_PILOT_TTS_API_VOICE", "").strip(),
            base_url=pick(base_url, "SAY_PILOT_TTS_BASE_URL", DEFAULT_BASE_URL).strip()
            or DEFAULT_BASE_URL,
            api_key=pick(api_key, "SAY_PILOT_TTS_API_KEY", ""),
            model=pick(model, "SAY_PILOT_TTS_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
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


class _PlaybackFailed(Exception):
    """播放可能已有声音，失败也不能切换引擎从头重播。"""


last_error: str = ""
last_error_hint: str = ""

_CURRENT_SESSION: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "say_pilot_tts_session", default=None,
)


@dataclass
class SpeechReport:
    config: TtsConfig
    engine: str = ""
    playback: str = ""
    interrupted: bool = False
    fallback_reason: str = ""
    elapsed_ms: int = 0
    error: str = ""
    hint: str = ""

    def public_dict(self) -> dict[str, object]:
        info = self.config.public_dict()
        if self.engine:
            info.update(engine=self.engine, actual_provider=self.engine, elapsed_ms=self.elapsed_ms)
            if self.engine == "api":
                info["voice"] = self.config.effective_api_voice()
        if self.playback:
            info["playback"] = self.playback
        if self.fallback_reason:
            info["fallback_reason"] = self.fallback_reason
        return info


_REPORT: contextvars.ContextVar[SpeechReport] = contextvars.ContextVar("say_pilot_tts_report")


@contextmanager
def track_speech(config: TtsConfig) -> Iterator[SpeechReport]:
    """把本次请求的配置、实际引擎和错误隔离在当前调用中。"""
    report = SpeechReport(config)
    previous = _REPORT.set(report)
    try:
        yield report
    finally:
        _REPORT.reset(previous)


@contextmanager
def session_scope(session_key: str | None) -> Iterator[None]:
    """让当前调用链里的朗读请求归到指定会话（MCP 工具与后台监听共享）。"""
    token = _CURRENT_SESSION.set(full_duplex.normalize_session_key(session_key))
    try:
        yield
    finally:
        _CURRENT_SESSION.reset(token)


def current_session_key() -> str | None:
    return _CURRENT_SESSION.get()


def _interrupted(started: float) -> bool:
    owner = current_session_key() or full_duplex.DEFAULT_SESSION_KEY
    return echo.interrupted_since(started, owner=owner)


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
    synthesize_only: bool = False,
) -> bool:
    """运行朗读进程；started 之后收到打断请求就立刻终止它。"""
    if _interrupted(started) or (not synthesize_only and not echo.set_playback("direct")):
        return False
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        if not synthesize_only:
            echo.set_playback("pending")
        return False
    deadline = time.monotonic() + _SPEAK_TIMEOUT_SECONDS
    if not synthesize_only:
        _REPORT.get().playback = "direct"
    running = False
    try:
        while True:
            code = proc.poll()
            if _interrupted(started):
                return False
            if code is not None:
                if code and not synthesize_only:
                    if running:
                        raise _PlaybackFailed(f"朗读进程异常退出（退出码 {code}）")
                    _REPORT.get().playback = ""
                    echo.set_playback("pending")
                return code == 0
            running = True
            if time.monotonic() >= deadline:
                if not synthesize_only:
                    raise _PlaybackFailed("朗读播放超时，已停止播放")
                return False
            time.sleep(_INTERRUPT_POLL_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        if not synthesize_only:
            raise _PlaybackFailed("无法确认朗读进程的播放状态") from exc
        raise
    finally:
        if proc.poll() is None:
            _stop_process(proc)


def _request_playback(
    path: str | Path, session_key: str | None, started: float,
) -> bool | None:
    """把全双工播放结果转换成 TTS 的布尔返回值与错误提示。"""
    report = _REPORT.get()
    if not echo.set_playback("duplex"):
        return False
    report.playback = "full_duplex"
    try:
        result = full_duplex.request_speak(path, session_key=session_key, started=started)
    except OSError as exc:
        raise _PlaybackFailed("无法确认全双工朗读的播放状态") from exc
    if result is None:
        report.playback = ""
        return None if echo.set_playback("pending") else False
    if result.get("ok") and not result.get("interrupted"):
        return True
    if result.get("interrupted") or _interrupted(started):
        report.interrupted = True
        echo.set_playback("pending")
        return False
    report.error = str(result.get("message") or "全双工音频播放失败")
    hint = result.get("hint")
    report.hint = str(hint) if hint else "检查麦克风与扬声器权限，或把 SAY_PILOT_VOICE_FULL_DUPLEX 设为 off"
    return False


def _speak_system_via_listener(
    exe: str, content: str, voice: str | None, started: float, session_key: str | None,
) -> bool | None:
    """先用 say 合成 AIFF，再交给全双工监听器统一播放与打断。"""
    report = _REPORT.get()
    with tempfile.TemporaryDirectory(prefix="say-pilot-say-") as tmp:
        audio_path = Path(tmp) / "speech.aiff"
        cmd = [exe, "-o", str(audio_path)] + (["-v", voice] if voice else []) + [content]
        if not _run_until_done(cmd, started=started, synthesize_only=True):
            if _interrupted(started):
                return False
            if not report.error:
                report.error = "系统 TTS（say）合成失败"
                report.hint = (
                    "检查 SAY_PILOT_TTS_VOICE 是否是有效的系统音色"
                    "（say -v '?' 可查看）"
                )
            return None
        if _interrupted(started):
            return False
        result = _request_playback(audio_path, session_key, started)
        if result is not None:
            return result
        # 监听器刚好退出：回退旧的直接朗读路径。
        direct = [exe] + (["-v", voice] if voice else []) + [content]
        ok = _run_until_done(direct, started=started)
        if not ok and not report.error and not _interrupted(started):
            report.error = "系统 TTS（say）朗读失败"
            report.hint = (
                "检查 SAY_PILOT_TTS_VOICE 是否是有效的系统音色"
                "（say -v '?' 可查看）"
            )
        return True if ok else None


def _speak_system(
    content: str, config: TtsConfig, started: float,
    session_key: str | None = None,
) -> bool | None:
    """True 表示已播完，False 表示禁止重播，只有 None 允许 auto 回退。"""
    report = _REPORT.get()
    voice = (config.voice or "").strip() or None
    try:
        if sys.platform == "darwin":
            exe = shutil.which("say")
            if not exe:
                report.error = "找不到 macOS 的 say 命令"
                report.hint = (
                    "确认系统自带的 /usr/bin/say 可用，"
                    "或把 SAY_PILOT_TTS_PROVIDER 设为 api"
                )
                return None
            if full_duplex.listener_available(session_key):
                return _speak_system_via_listener(
                    exe, content, voice, started, session_key,
                )
            cmd = [exe] + (["-v", voice] if voice else []) + [content]
            ok = _run_until_done(cmd, started=started)
            if not ok and not report.error and not _interrupted(started):
                report.error = "系统 TTS（say）朗读失败"
                report.hint = (
                    "检查 SAY_PILOT_TTS_VOICE 是否是有效的系统音色"
                    "（say -v '?' 可查看）"
                )
            return True if ok else None
        if sys.platform == "win32":
            ps = shutil.which("powershell") or shutil.which("pwsh")
            if not ps:
                report.error = "找不到 PowerShell，无法调用 System.Speech"
                report.hint = (
                    "确认 Windows PowerShell 可用，"
                    "或把 SAY_PILOT_TTS_PROVIDER 设为 api"
                )
                return None
            script = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "$n = [Environment]::GetEnvironmentVariable('SAY_PILOT_SAY_VOICE'); "
                "if ($n) { $s.SelectVoice($n) }; "
                "$t = [Environment]::GetEnvironmentVariable('SAY_PILOT_SAY_TEXT'); "
                "if ($t) { $s.Speak($t) }"
            )
            # 文本走环境变量，避免把用户内容拼进 PowerShell 脚本被解释。
            env = dict(os.environ, SAY_PILOT_SAY_TEXT=content)
            if voice:
                env["SAY_PILOT_SAY_VOICE"] = voice
            else:
                env.pop("SAY_PILOT_SAY_VOICE", None)
            ok = _run_until_done(
                [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                started=started,
                env=env,
            )
            if not ok and not report.error and not _interrupted(started):
                report.error = "系统 TTS（System.Speech）朗读失败"
                report.hint = "检查 SAY_PILOT_TTS_VOICE 是否是有效的系统音色名"
            return True if ok else None
        report.error = f"当前平台（{sys.platform}）不支持系统 TTS"
        report.hint = (
            "macOS 使用 say，Windows 使用 System.Speech；"
            "其他平台请把 SAY_PILOT_TTS_PROVIDER 设为 api"
        )
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        report.error = f"系统 TTS 启动失败：{exc}"
        report.hint = "确认系统 TTS 命令可用，或把 SAY_PILOT_TTS_PROVIDER 设为 api"
        return None


def _play_audio(
    audio: bytes, *, started: float, session_key: str | None = None,
) -> bool:
    """把 API 返回的 WAV 写到临时文件并用系统播放器朗读，结束后删除。"""
    report = _REPORT.get()
    fd = -1
    path = ""
    try:
        fd, path = tempfile.mkstemp(prefix="say-pilot-tts-", suffix=".wav")
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(audio)
        if sys.platform == "darwin":
            if full_duplex.listener_available(session_key):
                result = _request_playback(path, session_key, started)
                if result is not None:
                    return result
            exe = shutil.which("afplay")
            if not exe:
                report.error = "找不到 macOS 的 afplay，无法播放 API TTS 音频"
                report.hint = "确认系统自带的 /usr/bin/afplay 可用"
                return False
            return _run_until_done([exe, path], started=started)
        if sys.platform == "win32":
            ps = shutil.which("powershell") or shutil.which("pwsh")
            if not ps:
                report.error = "找不到 PowerShell，无法播放 API TTS 音频"
                report.hint = "Windows 需要 PowerShell 的 System.Media.SoundPlayer"
                return False
            script = (
                "Add-Type -AssemblyName System.Media; "
                "$p = New-Object System.Media.SoundPlayer $env:SAY_PILOT_TTS_FILE; "
                "$p.PlaySync(); $p.Dispose()"
            )
            env = dict(os.environ, SAY_PILOT_TTS_FILE=path)
            return _run_until_done(
                [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                started=started,
                env=env,
            )
        report.error = f"当前平台（{sys.platform}）不支持 API TTS 音频播放"
        report.hint = (
            "API TTS 音频播放目前支持 macOS（afplay）和 Windows（PowerShell SoundPlayer）"
        )
        return False
    except OSError as exc:
        report.error = f"写入或播放 TTS 临时音频失败：{exc}"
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


def _speak_api(
    content: str, config: TtsConfig, started: float,
    session_key: str | None = None,
) -> bool:
    """调用 OpenAI 兼容 POST /audio/speech 并播放返回的音频。"""
    report = _REPORT.get()
    if _interrupted(started):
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
        report.error = f"TTS 服务返回 HTTP {exc.code}" + (f"：{detail}" if detail else "")
        if exc.code in (401, 403):
            report.hint = (
                "检查 SAY_PILOT_TTS_API_KEY 是否有效，"
                "以及它是否属于 SAY_PILOT_TTS_BASE_URL 对应的服务"
            )
        elif exc.code == 404:
            report.hint = (
                "检查 SAY_PILOT_TTS_BASE_URL 是否指向支持 OpenAI 兼容 "
                "/audio/speech 的地址（通常带 /v1）"
            )
        else:
            report.hint = (
                "检查 SAY_PILOT_TTS_MODEL、SAY_PILOT_TTS_API_VOICE 与服务配额"
            )
        return False
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        report.error = f"连不上 TTS 服务 {config.base_url}：{exc}"
        report.hint = (
            "确认 TTS 服务已启动，并检查 SAY_PILOT_TTS_BASE_URL 与 "
            "SAY_PILOT_TTS_API_KEY"
        )
        return False
    if not audio:
        report.error = "TTS 服务返回了空音频"
        report.hint = "确认服务实现了 OpenAI 兼容的 POST /audio/speech（response_format=wav）"
        return False
    if _interrupted(started):
        return False
    ok = _play_audio(audio, started=started, session_key=session_key)
    if not ok and not report.interrupted and not report.error and not _interrupted(started):
        report.error = "API TTS 音频播放失败"
    return ok


def speak(
    text: str,
    *,
    voice: str | None = None,
    config: TtsConfig | None = None,
    session_key: str | None = None,
) -> bool:
    """按 provider 朗读一段文字；失败或被用户打断返回 False，不抛异常。"""
    global last_error, last_error_hint
    last_error = ""
    last_error_hint = ""
    content = text.strip()
    if not content:
        return False
    report = _REPORT.get(None)
    if config is None and report is not None:
        config = report.config
    if config is None:
        try:
            config = TtsConfig.from_env(voice=voice)
        except ConfigError:
            config = TtsConfig(voice=(voice or "").strip())
    elif voice is not None and voice.strip() != config.voice:
        config = replace(config, voice=voice.strip())
    provider = (config.provider or "system").strip().lower()
    if provider not in TTS_PROVIDERS:
        last_error = f"不支持的 TTS provider：{provider}"
        last_error_hint = "SAY_PILOT_TTS_PROVIDER 只能是 system、api 或 auto"
        return False
    # 合成期间可被取消，但不暂停收音。只有即将播放时才启用回声保护。
    max_seconds = max(5.0, config.timeout_s) + 2 * _SPEAK_TIMEOUT_SECONDS + 5.0
    key = full_duplex.normalize_session_key(
        session_key if session_key is not None else current_session_key()
    )
    owner = key or full_duplex.DEFAULT_SESSION_KEY
    if report is None:
        report = SpeechReport(config)
    else:
        report.config = config
        report.interrupted = False
        report.playback = report.fallback_reason = ""
        report.error = report.hint = ""
    report.engine = "api" if provider == "api" else "system"
    previous = _REPORT.set(report)
    began = time.monotonic()
    try:
        with session_scope(key), echo.speaking(
            max_seconds=max_seconds, owner=owner, pending=True,
        ) as started:
            # 关掉该行前已发出的请求，可能在关窗后才收到回复。
            if key and registry.is_closed(key):
                report.interrupted = True
                return False
            if provider == "api":
                ok = _speak_api(content, config, started, session_key=key)
            else:
                result = _speak_system(content, config, started, session_key=key)
                ok = result is True
                if (provider == "auto" and result is None and not report.playback
                        and not _interrupted(started)):
                    report.engine = "api"
                    report.fallback_reason = "system_failed_before_playback"
                    report.error = report.hint = ""
                    ok = _speak_api(content, config, started, session_key=key)
    except _PlaybackFailed as exc:
        report.error = str(exc)
        report.hint = "请检查播放器和音频设备。为避免重复朗读，本次不会自动重播"
        return False
    except OSError:
        report.error = "无法读写朗读状态或临时音频文件"
        report.hint = "检查配置目录和临时目录的写入权限及磁盘空间"
        return False
    finally:
        report.elapsed_ms = round((time.monotonic() - began) * 1000)
        _REPORT.reset(previous)
        # 保留直接调用 speak 的旧错误接口，MCP 使用各自的请求结果。
        last_error, last_error_hint = report.error, report.hint
    return ok


__all__ = [
    "DEFAULT_API_VOICE",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "TTS_PROVIDERS",
    "TtsConfig",
    "normalize_provider",
    "current_session_key",
    "session_scope",
    "track_speech",
    "speak",
]
