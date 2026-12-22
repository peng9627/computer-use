"""系统朗读（可选）：macOS ``say`` / Windows SAPI，不依赖第三方库。

音色来自 ``computer-use-mcp.conf`` 的 ``COMPUTER_USE_TTS_VOICE``，同名环境
变量优先；留空时沿用操作系统默认音色。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass

from ..plugin_config import ConfigError, load_config
from . import echo


@dataclass(frozen=True)
class TtsConfig:
    voice: str = ""

    @classmethod
    def from_env(cls, *, voice: str | None = None) -> "TtsConfig":
        if voice is not None:
            return cls(voice=voice.strip())
        return cls(voice=load_config().get("COMPUTER_USE_TTS_VOICE", "").strip())

    def public_dict(self) -> dict[str, str]:
        return {
            "engine": "system",
            "voice": self.voice or "system-default",
        }


def speak(text: str, *, voice: str | None = None) -> bool:
    """朗读一段文字；平台不支持或命令失败返回 False，不抛异常。"""
    content = text.strip()
    if not content:
        return False
    if voice is None:
        try:
            voice = TtsConfig.from_env().voice
        except ConfigError:
            voice = ""
    voice = (voice or "").strip() or None
    # 朗读全程写入跨进程静音窗口，让后台连续监听暂停采集、丢弃当前这句。
    with echo.speaking():
        try:
            if sys.platform == "darwin":
                exe = shutil.which("say")
                if not exe:
                    return False
                cmd = [exe] + (["-v", voice] if voice else []) + [content]
                return subprocess.run(cmd, check=False, timeout=60).returncode == 0
            if sys.platform == "win32":
                ps = shutil.which("powershell") or shutil.which("pwsh")
                if not ps:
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
                done = subprocess.run(
                    [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                    check=False, timeout=60, env=env,
                )
                return done.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return False


__all__ = ["TtsConfig", "speak"]
