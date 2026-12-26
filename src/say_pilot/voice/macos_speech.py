"""macOS 系统语音识别：通过独立 Speech.framework 辅助程序完成转写。

Python 进程自身没有 ``NSSpeechRecognitionUsageDescription``，直接调用
``SFSpeechRecognizer`` 会被 macOS TCC 以 SIGABRT 终止。这里在首次使用时把
包内的 Objective-C 源码编译成一个带 ``Info.plist`` 的独立 ``.app``，再通过
LaunchServices (``open -n -W``) 启动。独立 bundle 拥有稳定的 identifier，
系统授权只需要在首次使用时确认一次。

原生识别失败（未授权、语言不支持、超时、系统服务不可用等）由上层
``TranscriptionClient`` 自动回退到 OpenAI 兼容转写接口。Windows 不经过这里。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..plugin_config import user_config_dir
from .stt import SttError, clean_transcript, pcm16_to_wav

if os.name == "posix":
    import fcntl

APP_NAME = "say-pilot-speech-helper.app"
EXECUTABLE_NAME = "say-pilot-speech-helper"
_AUTH_LABELS = {
    0: "not_determined",
    1: "denied",
    2: "restricted",
    3: "authorized",
}
_LANGUAGE_ALIASES = {
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-hans": "zh-CN",
    "zh-tw": "zh-TW",
    "zh-hant": "zh-TW",
    "en": "en-US",
    "en-us": "en-US",
    "en-gb": "en-GB",
    "ja": "ja-JP",
    "ko": "ko-KR",
}


def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def _source_paths() -> tuple[Path, Path]:
    root = _package_dir()
    return root / "macos_speech_helper.m", root / "macos_speech_info.plist"


def helper_root() -> Path:
    override = os.environ.get("SAY_PILOT_SPEECH_HELPER_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return user_config_dir() / "macos-speech-helper"


def helper_app_path() -> Path:
    return helper_root() / APP_NAME


def _source_fingerprint(source: Path, plist: Path) -> str:
    digest = hashlib.sha256()
    digest.update(source.read_bytes())
    digest.update(b"\0")
    digest.update(plist.read_bytes())
    return digest.hexdigest()[:16]


def _compile_helper() -> Path:
    if sys.platform != "darwin":
        raise SttError(
            "当前系统不支持 macOS Speech 框架",
            "Windows 请使用 SAY_PILOT_STT_PROVIDER = \"api\" 的 OpenAI 兼容转写接口",
        )
    source, plist = _source_paths()
    if not source.is_file() or not plist.is_file():
        raise SttError(
            "安装包缺少 macOS Speech 辅助程序源码",
            "重新安装 say-pilot，或把 SAY_PILOT_STT_PROVIDER 改回 api",
        )
    clang = shutil.which("clang")
    if not clang:
        raise SttError(
            "找不到 clang，无法编译 macOS Speech 辅助程序",
            "安装 Xcode Command Line Tools（xcode-select --install），"
            "或把 SAY_PILOT_STT_PROVIDER 改回 api",
        )

    root = helper_root()
    app = helper_app_path()
    executable = app / "Contents" / "MacOS" / EXECUTABLE_NAME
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
            return app

        root.mkdir(parents=True, exist_ok=True)
        contents = app / "Contents"
        macos = contents / "MacOS"
        macos.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(plist, info_plist)
        tmp_executable = macos / f".{EXECUTABLE_NAME}.{os.getpid()}.tmp"
        try:
            done = subprocess.run(
                [clang, "-fobjc-arc", "-O2", "-framework", "Foundation",
                 "-framework", "Speech", str(source), "-o", str(tmp_executable)],
                capture_output=True, text=True, timeout=120,
            )
            if done.returncode != 0:
                detail = (done.stderr or done.stdout or "").strip().splitlines()
                reason = detail[-1] if detail else f"退出码 {done.returncode}"
                raise SttError(
                    f"编译 macOS Speech 辅助程序失败：{reason}",
                    "确认 Xcode Command Line Tools 可用；"
                    "或把 SAY_PILOT_STT_PROVIDER 改回 api",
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
        return app
    except SttError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise SttError(
            f"准备 macOS Speech 辅助程序失败：{exc}",
            "检查 ~/.config/say-pilot 的写入权限；"
            "或把 SAY_PILOT_STT_PROVIDER 改回 api",
        ) from exc


_compile_lock = threading.Lock()
_helper_call_lock = threading.Lock()


def ensure_helper() -> Path:
    """编译或复用稳定路径下的辅助 app，返回 ``.app`` 路径。"""
    if sys.platform != "darwin":
        raise SttError(
            "当前系统不支持 macOS Speech 框架",
            "Windows 请使用 SAY_PILOT_STT_PROVIDER = \"api\" 的 OpenAI 兼容转写接口",
        )
    with _compile_lock:
        return _compile_helper()


def available() -> bool:
    """是否可以在当前机器上尝试 macOS 原生识别（不触发编译和授权）。"""
    if sys.platform != "darwin":
        return False
    source, plist = _source_paths()
    return source.is_file() and plist.is_file()


def _locale_identifier(language: str) -> str:
    raw = (language or "").strip().replace("_", "-")
    if not raw:
        return ""
    return _LANGUAGE_ALIASES.get(raw.lower(), raw)


def _normalize_authorization(value: Any) -> str:
    if isinstance(value, int):
        return _AUTH_LABELS.get(value, str(value))
    text = str(value or "").strip()
    if not text:
        return "unavailable"
    return text if text in _AUTH_LABELS.values() else text.lower()


def _read_helper_payload(stdout_path: Path, stderr_path: Path) -> dict[str, Any]:
    try:
        raw = stdout_path.read_text(encoding="utf-8")
    except OSError:
        raw = ""
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload

    stderr = ""
    try:
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    lines = [line for line in stderr.splitlines() if line.strip()]
    detail = lines[-1] if lines else "辅助程序没有输出 JSON"
    return {
        "ok": False,
        "error": "HELPER_FAILED",
        "message": f"macOS Speech 辅助程序异常：{detail}",
    }


@contextmanager
def _serialized_helper_call():
    """同一时刻只运行一个 Speech helper，避免系统识别服务返回并发错误 209。"""
    with _helper_call_lock:
        if os.name != "posix":
            yield
            return
        guard = None
        try:
            root = helper_root()
            root.mkdir(parents=True, exist_ok=True)
            guard = (root / ".helper-call.lock").open("a")
            fcntl.flock(guard, fcntl.LOCK_EX)
        except OSError as exc:
            if guard is not None:
                guard.close()
            raise SttError(
                f"无法锁定 macOS Speech 辅助程序：{exc}",
                "检查 ~/.config/say-pilot 的写入权限；或稍后重试",
            ) from exc
        try:
            yield
        finally:
            try:
                fcntl.flock(guard, fcntl.LOCK_UN)
            finally:
                guard.close()


def _run_helper(args: list[str], *, timeout_s: float) -> dict[str, Any]:
    with _serialized_helper_call():
        return _run_helper_process(args, timeout_s=timeout_s)


def _run_helper_process(args: list[str], *, timeout_s: float) -> dict[str, Any]:
    app = ensure_helper()
    open_bin = shutil.which("open")
    if not open_bin:
        raise SttError(
            "找不到 open 命令，无法启动 macOS Speech 辅助程序",
            "确认在完整 macOS 环境中运行，或把 SAY_PILOT_STT_PROVIDER 改回 api",
        )
    with tempfile.TemporaryDirectory(prefix="say-pilot-speech-") as tmp:
        root = Path(tmp)
        stdout_path = root / "stdout.json"
        stderr_path = root / "stderr.log"
        cmd = [
            open_bin, "-n", "-W", "-a", str(app),
            "--stdout", str(stdout_path), "--stderr", str(stderr_path),
            "--args", *args, "--parent-pid", str(os.getpid()),
        ]
        try:
            done = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout_s,
                env=os.environ.copy(),
            )
        except subprocess.TimeoutExpired as exc:
            raise SttError(
                "等待 macOS Speech 辅助程序超时",
                "检查系统弹窗是否等待确认，或稍后重试；也可以配置 API 转写作为回退",
            ) from exc
        except OSError as exc:
            raise SttError(
                f"无法启动 macOS Speech 辅助程序：{exc}",
                "检查 Xcode Command Line Tools 与系统权限；"
                "也可以把 SAY_PILOT_STT_PROVIDER 改回 api",
            ) from exc
        payload = _read_helper_payload(stdout_path, stderr_path)
        payload.setdefault("ok", False)
        payload["_returncode"] = done.returncode
        if done.returncode != 0 and payload.get("ok"):
            payload["ok"] = False
            payload.setdefault("error", "HELPER_FAILED")
        if not payload.get("message") and payload.get("error"):
            payload["message"] = str(payload["error"])
        return payload


def _error_from_payload(payload: dict[str, Any]) -> SttError:
    code = str(payload.get("error") or "HELPER_FAILED").strip()
    message = str(payload.get("message") or code)
    hint = payload.get("hint")
    if code == "PERMISSION_DENIED":
        hint = hint or (
            "打开 系统设置 → 隐私与安全性 → 语音识别，允许 say-pilot-speech-helper；"
            "或把 SAY_PILOT_STT_PROVIDER 改回 api"
        )
    elif code == "PERMISSION_PENDING":
        message = "等待 macOS 语音识别授权"
        hint = hint or "请在系统弹窗中点击允许；之后重试即可"
    elif code == "LANGUAGE_NOT_SUPPORTED":
        hint = hint or (
            "检查 SAY_PILOT_STT_LANGUAGE（如 zh / en），"
            "或在系统设置中添加听写语言；也可以使用 api 转写"
        )
    elif code == "TIMEOUT":
        hint = hint or "检查系统听写服务与网络；也可以配置 API 转写作为回退"
    elif code == "RECOGNIZER_UNAVAILABLE":
        hint = hint or "检查 系统设置 → 键盘 → 听写 是否启用，或稍后重试"
    elif code == "HELPER_FAILED":
        hint = hint or "重新安装 say-pilot 或检查 clang / Xcode Command Line Tools"
    return SttError(message, str(hint) if hint else None)


def native_status(language: str = "") -> dict[str, object]:
    """只读状态：是否已准备、是否已授权、语言是否受支持（不弹出授权框）。"""
    if not available():
        return {"available": False, "authorization": "unavailable"}
    try:
        payload = _run_helper(["status", _locale_identifier(language)], timeout_s=20.0)
    except SttError as exc:
        return {
            "available": False,
            "authorization": "unavailable",
            "error": str(exc),
            "hint": exc.hint,
        }
    if (
        not payload.get("ok")
        and payload.get("error") == "HELPER_FAILED"
        and not payload.get("authorization")
    ):
        return {
            "available": False,
            "authorization": "unavailable",
            "error": payload.get("message"),
            "hint": payload.get("hint"),
        }
    info: dict[str, object] = {
        "available": True,
        "authorization": _normalize_authorization(payload.get("authorization")),
        "helper": str(helper_app_path()),
    }
    if payload.get("locale"):
        info["locale"] = payload["locale"]
    if "language_supported" in payload:
        info["language_supported"] = bool(payload.get("language_supported"))
    return info


class MacOSSpeechClient:
    """用系统 Speech.framework 把 PCM16 单声道音频转成文本。"""

    def __init__(self, timeout_s: float = 30.0) -> None:
        self.timeout_s = max(1.0, min(float(timeout_s or 30.0), 120.0))
        self._lock = threading.Lock()
        self._warm_started = False

    def warm_up(self) -> None:
        """后台预热辅助程序并触发首次授权，不阻塞监听启动。"""
        if sys.platform != "darwin":
            return
        with self._lock:
            if self._warm_started:
                return
            self._warm_started = True

        def run() -> None:
            try:
                _run_helper(["authorize"], timeout_s=min(self.timeout_s + 20.0, 60.0))
            except SttError:
                pass

        threading.Thread(
            target=run, daemon=True, name="say-pilot-speech-warmup"
        ).start()

    def transcribe(
        self,
        pcm: bytes,
        sample_rate: int = 16000,
        language: str | None = None,
    ) -> str:
        if not pcm:
            return ""
        if sys.platform != "darwin":
            raise SttError(
                "当前系统不支持 macOS Speech 框架",
                "Windows 请使用 SAY_PILOT_STT_PROVIDER = \"api\" 的 OpenAI 兼容转写接口",
            )
        path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
                handle.write(pcm16_to_wav(pcm, sample_rate))
                path = Path(handle.name)
            command = ["transcribe", str(path), _locale_identifier(language or ""),
                       f"{self.timeout_s:.1f}"]
            payload = _run_helper(
                command,
                timeout_s=self.timeout_s + 20.0,
            )
            if not payload.get("ok"):
                error = _error_from_payload(payload)
                message = str(error).lower()
                if "error 209" in message or "retry" in message:
                    time.sleep(0.15)
                    payload = _run_helper(command, timeout_s=self.timeout_s + 20.0)
                    if not payload.get("ok"):
                        raise _error_from_payload(payload)
                else:
                    raise error
            text = payload.get("text")
            if not isinstance(text, str):
                raise SttError(
                    "macOS Speech 辅助程序返回缺少 text",
                    "检查辅助程序版本，或把 SAY_PILOT_STT_PROVIDER 改回 api",
                )
            return clean_transcript(text)
        finally:
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass


__all__ = [
    "APP_NAME",
    "EXECUTABLE_NAME",
    "MacOSSpeechClient",
    "available",
    "ensure_helper",
    "helper_app_path",
    "helper_root",
    "native_status",
]
