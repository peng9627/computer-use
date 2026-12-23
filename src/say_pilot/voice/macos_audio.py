"""macOS 底层音频辅助程序：AVAudioEngine + VoiceProcessingIO 全双工。

Python 侧的 `sounddevice/afplay/say` 只能看到彼此独立的音频流；
这里在首次使用时把包内的 Objective-C 源码编译成一个后台 `.app`，
在同一个 `AVAudioEngine` 里同时挂载麦克风采集与 TTS 播放节点并开启
系统 VoiceProcessingIO（AEC/NS，关闭 AGC 以避免抬高环境声）。编译失败或非 macOS 时由上层回退旧链路。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from ..plugin_config import user_config_dir

APP_NAME = "say-pilot-audio-helper.app"
EXECUTABLE_NAME = "say-pilot-audio-helper"


class AudioHelperError(RuntimeError):
    """原生音频辅助程序无法准备或启动。"""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

    def to_dict(self) -> dict[str, str]:
        out = {"error": "AUDIO_HELPER_ERROR", "message": str(self)}
        if self.hint:
            out["hint"] = self.hint
        return out


def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def _source_paths() -> tuple[Path, Path]:
    root = _package_dir()
    return root / "macos_audio_helper.m", root / "macos_audio_info.plist"


def helper_root() -> Path:
    override = os.environ.get("SAY_PILOT_AUDIO_HELPER_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return user_config_dir() / "macos-audio-helper"


def helper_app_path() -> Path:
    return helper_root() / APP_NAME


def helper_executable_path() -> Path:
    return helper_app_path() / "Contents" / "MacOS" / EXECUTABLE_NAME


def _source_fingerprint(source: Path, plist: Path) -> str:
    digest = hashlib.sha256()
    digest.update(source.read_bytes())
    digest.update(b"\0")
    digest.update(plist.read_bytes())
    return digest.hexdigest()[:16]


def _compile_helper() -> Path:
    if sys.platform != "darwin":
        raise AudioHelperError(
            "当前系统不支持 macOS 音频辅助程序",
            "Windows 继续使用旧的录音与播放链路",
        )
    source, plist = _source_paths()
    if not source.is_file() or not plist.is_file():
        raise AudioHelperError(
            "安装包缺少 macOS 音频辅助程序源码",
            "重新安装 say-pilot 会恢复文件",
        )
    clang = shutil.which("clang")
    if not clang:
        raise AudioHelperError(
            "找不到 clang，无法编译 macOS 音频辅助程序",
            "安装 Xcode Command Line Tools（xcode-select --install）后重试",
        )

    root = helper_root()
    app = helper_app_path()
    executable = helper_executable_path()
    info_plist = app / "Contents" / "Info.plist"
    fingerprint = _source_fingerprint(source, plist)
    marker = root / ".helper-version"

    try:
        if (
            executable.is_file()
            and os.access(executable, os.X_OK)
            and info_plist.is_file()
            and marker.is_file()
            and marker.read_text(encoding="utf-8").strip() == fingerprint
        ):
            return executable

        root.mkdir(parents=True, exist_ok=True)
        macos = executable.parent
        macos.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(plist, info_plist)
        tmp_executable = macos / f".{EXECUTABLE_NAME}.{os.getpid()}.tmp"
        try:
            done = subprocess.run(
                [
                    clang, "-fobjc-arc", "-fblocks", "-O2",
                    "-mmacosx-version-min=10.15",
                    "-framework", "Foundation",
                    "-framework", "AVFoundation",
                    f"-Wl,-sectcreate,__TEXT,__info_plist,{plist}",
                    str(source), "-o", str(tmp_executable),
                ],
                capture_output=True, text=True, timeout=180,
            )
            if done.returncode != 0:
                detail = (done.stderr or done.stdout or "").strip().splitlines()
                reason = detail[-1] if detail else f"退出码 {done.returncode}"
                raise AudioHelperError(
                    f"编译 macOS 音频辅助程序失败：{reason}",
                    "确认 Xcode Command Line Tools 可用；"
                    "或把 SAY_PILOT_VOICE_FULL_DUPLEX 设为 off 使用旧录音链路",
                )
            os.replace(tmp_executable, executable)
        finally:
            tmp_executable.unlink(missing_ok=True)

        codesign = shutil.which("codesign")
        if codesign:
            subprocess.run(
                [codesign, "--force", "--sign", "-", "--timestamp=none", str(app)],
                capture_output=True, text=True, timeout=60,
            )
        marker.write_text(fingerprint + "\n", encoding="utf-8")
        return executable
    except AudioHelperError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioHelperError(
            f"准备 macOS 音频辅助程序失败：{exc}",
            "检查 ~/.config/say-pilot 的写入权限；"
            "或把 SAY_PILOT_VOICE_FULL_DUPLEX 设为 off",
        ) from exc


_compile_lock = threading.Lock()


def ensure_helper() -> Path:
    """编译或复用稳定路径下的辅助程序，返回可执行文件路径。"""
    if sys.platform != "darwin":
        raise AudioHelperError(
            "当前系统不支持 macOS 音频辅助程序",
            "Windows 继续使用旧的录音与播放链路",
        )
    with _compile_lock:
        return _compile_helper()


def available() -> bool:
    """当前机器是否具备尝试原生全双工的条件（不触发编译）。"""
    if sys.platform != "darwin":
        return False
    source, plist = _source_paths()
    return source.is_file() and plist.is_file()


__all__ = [
    "APP_NAME",
    "EXECUTABLE_NAME",
    "AudioHelperError",
    "available",
    "ensure_helper",
    "helper_app_path",
    "helper_executable_path",
    "helper_root",
]

