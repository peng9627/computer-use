"""系统朗读（可选）：macOS ``say`` / Windows SAPI，不依赖第三方库。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys


def speak(text: str, *, voice: str | None = None) -> bool:
    """朗读一段文字；平台不支持或命令失败返回 False，不抛异常。"""
    content = text.strip()
    if not content:
        return False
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
                "$t = [Environment]::GetEnvironmentVariable('COMPUTER_USE_SAY_TEXT'); "
                "if ($t) { $s.Speak($t) }"
            )
            # 文本走环境变量，避免把用户内容拼进 PowerShell 脚本被解释。
            env = dict(os.environ, COMPUTER_USE_SAY_TEXT=content)
            done = subprocess.run(
                [ps, "-NoProfile", "-NonInteractive", "-Command", script],
                check=False, timeout=60, env=env,
            )
            return done.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    return False


__all__ = ["speak"]
