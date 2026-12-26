"""全双工语音监听：原生 AEC 采集 + 统一播放队列 + 实时打断（Barge-in）。

``macos_audio_helper`` 把麦克风采集与 TTS 播放挂在同一个 AVAudioEngine 下并开启
系统 VoiceProcessingIO，这里负责把采集到的 16 kHz PCM 持续喂给端点检测器：

* 朗读期间冻结环境底噪，结合 WebRTC VAD、基音和短时能量变化确认插话。
* 用户整句话继续留在检测器里，说完后作为一条完整语音交给上层转写。
* 本会话的 TTS 进程通过 Unix socket 把合成好的音频交给监听进程播放；若监听器
  不存在或启动失败，调用方回退旧的 ``say/afplay`` 链路。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import queue
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future
from pathlib import Path
from typing import Any, Callable

from ..plugin_config import ConfigError, config_path, load_config
from . import barge_in, echo, macos_audio
from .capture import MAX_PENDING_UTTERANCES, MicError
from .endpoint import (
    CONTINUOUS_END_SILENCE_MS, CONTINUOUS_MAX_SECONDS, EndpointDetector, EndpointEvent,
    frame_level, has_pitch, is_tonal,
)

DEFAULT_SESSION_KEY = "default"
CONFIRM_MS = 160
_BARGE_FRAME_MS = 20
_BARGE_BASELINE_MS = 2000
_BARGE_MARGIN_DB = 9.0
_BARGE_MIN_DB = -42.0
_BARGE_MAX_DB = -24.0
_SPEAK_WAIT_SECONDS = 65.0
_READY_TIMEOUT_SECONDS = 35.0
_AUDIO_TIMEOUT_SECONDS = 3.0
_MAX_UNIX_PATH = 100


class FullDuplexError(RuntimeError):
    """全双工监听无法启动；上层捕获后应回退旧的录音链路。"""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

    def to_dict(self) -> dict[str, str]:
        out = {"error": "FULL_DUPLEX_ERROR", "message": str(self)}
        if self.hint:
            out["hint"] = self.hint
        return out


def normalize_session_key(session_key: str | None) -> str | None:
    if not session_key:
        return None
    key = re.sub(r"[^A-Za-z0-9_-]", "", str(session_key))[:32]
    return key or None


def _socket_key(session_key: str | None) -> str:
    return normalize_session_key(session_key) or DEFAULT_SESSION_KEY


def socket_path(session_key: str | None) -> Path:
    key = _socket_key(session_key)
    candidate = config_path().parent / f"voice-fd-{key}.sock"
    if len(os.fsencode(str(candidate))) > _MAX_UNIX_PATH:
        digest = hashlib.sha256(str(candidate).encode("utf-8")).hexdigest()[:16]
        candidate = Path(tempfile.gettempdir()) / f"saypilot-fd-{digest}.sock"
    return candidate


def enabled() -> bool:
    """是否启用全双工：macOS 默认开启，SAY_PILOT_VOICE_FULL_DUPLEX 可强制开关。"""
    if sys.platform != "darwin":
        return False
    try:
        raw = load_config().get("SAY_PILOT_VOICE_FULL_DUPLEX", "auto")
    except ConfigError:
        raw = "auto"
    value = (raw or "auto").strip().lower()
    if value in ("off", "false", "0", "no", "disabled"):
        return False
    return True


def listener_available(session_key: str | None) -> bool:
    path = socket_path(session_key)
    if not path.exists():
        return False
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.2)
    try:
        probe.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def cleanup_stale_socket(session_key: str | None) -> None:
    """强制停止后只清理拒绝连接的原套接字，不删除同名新监听。"""
    path = socket_path(session_key)
    try:
        if path.is_symlink() or not path.is_socket():
            return
        original = path.stat()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                if path.stat().st_ino == original.st_ino:
                    path.unlink()
    except OSError:
        pass


def _connect(session_key: str | None) -> socket.socket | None:
    path = socket_path(session_key)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(0.5)
    try:
        conn.connect(str(path))
        return conn
    except OSError:
        conn.close()
        return None


def _parse_response(msg: dict[str, Any]) -> dict[str, Any]:
    interrupted = bool(msg.get("interrupted"))
    out: dict[str, Any] = {
        "ok": bool(msg.get("ok")) and not interrupted,
        "interrupted": interrupted,
    }
    for field in ("error", "message", "hint"):
        value = msg.get(field)
        if value:
            out[field] = str(value)
    if not out["ok"] and not interrupted and "error" not in out:
        out["error"] = "PLAYBACK_FAILED"
    return out


def request_speak(
    path: str | Path,
    *,
    session_key: str | None,
    started: float,
    timeout: float = _SPEAK_WAIT_SECONDS,
) -> dict[str, Any] | None:
    """把音频文件交给当前会话的全双工监听器播放。

    返回 ``None`` 表示监听器不存在（调用方应走旧播放路径）；
    只要请求已经送达，无论成功、被打断还是出错都返回结构化结果，避免重复播放。
    """
    audio_path = str(path)
    if not Path(audio_path).is_file():
        return {"ok": False, "error": "INVALID_PATH", "message": "TTS 音频文件不存在"}
    conn = _connect(session_key)
    if conn is None:
        return None
    request_id = uuid.uuid4().hex
    payload = json.dumps(
        {
            "cmd": "speak",
            "id": request_id,
            "path": audio_path,
            "started": float(started),
        },
        ensure_ascii=False,
    ).encode("utf-8") + b"\n"
    notified = False
    try:
        conn.sendall(payload)
    except OSError as exc:
        conn.close()
        return {"ok": False, "error": "SPEAK_SEND_FAILED", "message": f"无法发送朗读请求：{exc}"}

    buffer = b""
    deadline = time.monotonic() + float(timeout)
    try:
        while True:
            if not notified and echo.interrupted_since(started, owner=_socket_key(session_key)):
                notified = True
                _send_command(socket_path(session_key), {"cmd": "interrupt"})
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _send_command(socket_path(session_key), {"cmd": "interrupt"})
                return {"ok": False, "error": "PLAYBACK_TIMEOUT", "message": "等待语音播放完成超时"}
            conn.settimeout(min(0.2, remaining))
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError as exc:
                return {"ok": False, "error": "LISTENER_GONE", "message": f"全双工监听连接中断：{exc}"}
            if not chunk:
                return {"ok": False, "error": "LISTENER_GONE", "message": "全双工监听意外断开"}
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if isinstance(msg, dict):
                    return _parse_response(msg)
    finally:
        conn.close()


def _send_command(path: Path, command: dict[str, Any], timeout: float = 0.5) -> bool:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    try:
        conn.connect(str(path))
        conn.sendall(json.dumps(command, ensure_ascii=False).encode("utf-8") + b"\n")
        try:
            conn.recv(4096)
        except OSError:
            pass
        return True
    except OSError:
        return False
    finally:
        conn.close()


def request_interrupt(session_key: str | None) -> bool:
    path = socket_path(session_key)
    if not path.exists():
        return False
    return _send_command(path, {"cmd": "interrupt"}, timeout=0.3)


def interrupt_listener(session_key: str | None) -> bool:
    """通知指定会话的全双工监听器立刻打断正在进行的朗读。"""
    return request_interrupt(session_key)


def interrupt_all_listeners() -> int:
    """通知所有会话的全双工监听器打断朗读；返回已送达的数量。"""
    roots = [config_path().parent, Path(tempfile.gettempdir())]
    seen: set[Path] = set()
    count = 0
    for root in roots:
        try:
            candidates = list(root.glob("voice-fd-*.sock")) + list(root.glob("saypilot-fd-*.sock"))
        except OSError:
            continue
        for path in candidates:
            if path in seen:
                continue
            seen.add(path)
            if _send_command(path, {"cmd": "interrupt"}, timeout=0.3):
                count += 1
    return count


class BargeInGate:
    """判断朗读期间是否有真正的近端人声，避免回声或环境底噪触发打断。"""

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        frame_ms: int = _BARGE_FRAME_MS,
        confirm_ms: int = CONFIRM_MS,
        margin_db: float = _BARGE_MARGIN_DB,
        baseline_ms: int = _BARGE_BASELINE_MS,
        speech_db: float = _BARGE_MIN_DB,
    ) -> None:
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.confirm_ms = max(frame_ms, int(confirm_ms))
        self.margin_db = float(margin_db)
        self.speech_db = float(speech_db)
        self._frame_bytes = sample_rate * frame_ms // 1000 * 2
        self._recent: deque[float] = deque(maxlen=max(1, baseline_ms // frame_ms))
        self._carry = b""
        self._required = math.ceil(self.confirm_ms / frame_ms)
        self._votes: deque[tuple[float, bool, bool] | None] = deque(maxlen=self._required + 1)
        try:
            import webrtcvad
        except ImportError:
            self._vad = None
        else:
            self._vad = webrtcvad.Vad(1)
        self._baseline_db: float | None = None
        self._armed = False

    @property
    def armed(self) -> bool:
        return self._armed

    @property
    def has_candidate(self) -> bool:
        return any(vote is not None for vote in self._votes)

    @property
    def voiced_frame(self) -> bool:
        return bool(self._votes and self._votes[-1] is not None)

    @property
    def threshold_db(self) -> float:
        baseline = -60.0 if self._baseline_db is None else self._baseline_db
        return max(self.speech_db, min(_BARGE_MAX_DB, baseline + self.margin_db))

    def arm(self) -> None:
        """开始朗读时冻结播放前的环境底噪，朗读期间不再用回声更新它。"""
        if self._recent:
            ordered = sorted(self._recent)
            index = min(len(ordered) - 1, int(len(ordered) * 0.2))
            self._baseline_db = ordered[index]
        else:
            self._baseline_db = None
        self._votes.clear()
        self._carry = b""
        self._armed = True

    def disarm(self) -> None:
        self._armed = False
        self._votes.clear()
        self._carry = b""

    def feed(self, pcm: bytes) -> bool:
        """每个窗口容许一个短缺口，缺口本身不计入人声时长。"""
        data = self._carry + pcm if self._carry else pcm
        offset = 0
        size = self._frame_bytes
        triggered = False
        while len(data) - offset >= size:
            frame = data[offset:offset + size]
            offset += size
            samples = struct.unpack(f"<{size // 2}h", frame)
            level = frame_level(samples)
            if not self._armed:
                self._recent.append(level)
                continue
            speech = self._vad is None or self._vad.is_speech(frame, self.sample_rate)
            if level <= self.threshold_db or is_tonal(samples, self.sample_rate):
                self._votes.append(None)
                continue
            pitched = has_pitch(samples, self.sample_rate)
            # 轻声时 VAD 偶尔提前收尾，最多允许两帧有谐波的延续音补足窗口。
            if not speech and not (pitched and self.has_candidate):
                self._votes.append(None)
                continue
            self._votes.append((level, pitched, speech))
            votes = [vote for vote in self._votes if vote is not None]
            if len(votes) < self._required:
                continue
            if sum(vote[2] for vote in votes) < self._required - min(2, self._required // 4):
                continue
            if sum(vote[1] for vote in votes) < min(3, self._required):
                continue
            # 一个突发尖峰叠加稳定背景音也会拉大极差，长窗口去掉两端各一帧。
            levels = sorted(vote[0] for vote in votes)
            if len(levels) >= 6:
                levels = levels[1:-1]
            if self._required > 1 and levels[-1] - levels[0] < 1.0:
                continue
            triggered = True
            self._votes.clear()
            break
        self._carry = data[offset:]
        return triggered


class FullDuplexListener:
    """一个会话的全双工音频会话：启动原生 helper、持续 VAD、接收播放请求。"""

    def __init__(
        self,
        session_key: str | None = None,
        *,
        max_ms: int = int(CONTINUOUS_MAX_SECONDS * 1000),
        confirm_ms: int = CONFIRM_MS,
        on_pause: Callable[[bytes], Future[str] | None] | None = None,
    ) -> None:
        self.session_key = _socket_key(session_key)
        self.max_ms = max(1000, int(max_ms))
        self.on_pause = on_pause
        self._early: Future[str] | None = None
        self.error: str | None = None
        self.error_hint: str | None = None
        self._detector = EndpointDetector(
            16000, max_ms=self.max_ms, end_silence_ms=CONTINUOUS_END_SILENCE_MS,
        )
        self._barge_gate = BargeInGate(confirm_ms=max(1, int(confirm_ms)))
        self._work_gate = BargeInGate(confirm_ms=max(1, int(confirm_ms)))
        self._generation = barge_in.generation(self.session_key)
        self._owned_generation: int | None = None
        self._interrupted_utterance = False
        self._candidate: deque[bytes] = deque(maxlen=math.ceil(confirm_ms / _BARGE_FRAME_MS) + 3)
        self._partial = b""
        self._continuation_ms = 0
        self._tail_until = 0.0
        self._playback_id: str | None = None
        self._utterances: queue.Queue[dict[str, Any] | None] = queue.Queue(MAX_PENDING_UTTERANCES)
        self._overflow: MicError | None = None
        self._pending: dict[str, dict[str, Any]] = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._speak_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._last_audio_at: float | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._server: socket.socket | None = None
        self._socket_file: Path | None = None
        self._threads: list[threading.Thread] = []
        self._stderr_lines: list[str] = []
        self._stderr_lock = threading.Lock()
        self._playing = False
        self._suppressing = False
        self._stopped = False

    # -- 生命周期 -----------------------------------------------------------

    @property
    def running(self) -> bool:
        proc = self._proc
        return (
            not self._stop_event.is_set()
            and proc is not None
            and proc.poll() is None
            and not self.error
        )

    @property
    def playing(self) -> bool:
        return self._playing

    def start(self) -> None:
        if sys.platform != "darwin":
            raise FullDuplexError("全双工语音目前只支持 macOS", "Windows 继续使用旧的录音链路")
        try:
            executable = macos_audio.ensure_helper()
        except macos_audio.AudioHelperError as exc:
            raise FullDuplexError(str(exc), exc.hint) from exc

        if self._stop_event.is_set():
            raise FullDuplexError("已暂停语音监听")
        sock = socket_path(self.session_key)
        self._bind_socket(sock)
        try:
            barge_in.register_listener(self.session_key)
            with self._write_lock:
                if self._stop_event.is_set():
                    self._cleanup_socket()
                    raise FullDuplexError("已暂停语音监听")
                self._proc = subprocess.Popen(
                    [str(executable), "--parent-pid", str(os.getpid())],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    env=dict(os.environ),
                )
        except OSError as exc:
            self._cleanup_socket()
            raise FullDuplexError(f"无法启动 macOS 音频辅助程序：{exc}") from exc

        for target, name in (
            (self._read_stdout, "say-pilot-fd-stdout"),
            (self._read_stderr, "say-pilot-fd-stderr"),
            (self._accept_loop, "say-pilot-fd-accept"),
            (self._watch_audio, "say-pilot-fd-watch"),
        ):
            thread = threading.Thread(target=target, daemon=True, name=name)
            thread.start()
            self._threads.append(thread)

        if not self._ready_event.wait(_READY_TIMEOUT_SECONDS):
            message = self.error or "启动 macOS 音频辅助程序超时"
            hint = self.error_hint
            self.stop()
            raise FullDuplexError(message, hint)
        if self.error or not self.running:
            message = self.error or "macOS 音频辅助程序未能就绪"
            hint = self.error_hint
            self.stop()
            raise FullDuplexError(message, hint)

    def request_stop(self) -> None:
        """立即通知采集端退出，进程回收留给监听线程。"""
        with self._write_lock:
            if not self._stop_event.is_set():
                self._stop_event.set()
                self._ready_event.set()
                self._send_command_locked({"cmd": "quit"})

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.request_stop()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
        self._cleanup_socket()
        self._wake_pending("LISTENER_STOPPED", "全双工监听已停止")
        self._enqueue(None)
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=0.5)
        if self._owned_generation is not None:
            barge_in.release(self.session_key, generation=self._owned_generation)
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass

    def _enqueue(self, item: dict[str, Any] | None) -> None:
        # 音频线程也负责播放响应，积压时不能阻塞停播和退出。
        try:
            self._utterances.put_nowait(item)
        except queue.Full:
            if item is not None:
                self._overflow = MicError("待转写语音过多，已暂停录音", "检查转写服务响应速度后重新监听")
                self.error = str(self._overflow)
                self._wake_pending("TRANSCRIPTION_OVERFLOW", self.error)
                with self._write_lock:
                    self._send_command_locked({"cmd": "quit"})

    def next_utterance(self, timeout: float | None = 0.5) -> dict[str, Any] | None:
        if self._overflow is not None:
            raise self._overflow
        try:
            return self._utterances.get(timeout=timeout)
        except queue.Empty:
            return None

    # -- socket 服务 --------------------------------------------------------

    def _bind_socket(self, path: Path) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        if path.exists():
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.2)
            try:
                probe.connect(str(path))
                probe.close()
                raise FullDuplexError(
                    "当前会话已有全双工监听在运行",
                    "关闭旧的监听后再试，或使用另一个会话",
                )
            except OSError:
                probe.close()
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            server.listen(8)
            server.settimeout(0.2)
        except OSError as exc:
            server.close()
            raise FullDuplexError(f"无法创建全双工监听 socket：{exc}") from exc
        self._server = server
        self._socket_file = path

    def _cleanup_socket(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.close()
            except OSError:
                pass
        path = self._socket_file
        self._socket_file = None
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            server = self._server
            if server is None:
                return
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(
                target=self._serve_connection, args=(conn,), daemon=True,
                name="say-pilot-fd-client",
            ).start()

    def _serve_connection(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(2.0)
            data = b""
            while b"\n" not in data and len(data) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.split(b"\n", 1)[0].strip()
            if not line:
                return
            try:
                command = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                return
            if not isinstance(command, dict):
                return
            name = str(command.get("cmd") or "")
            if name == "interrupt":
                self._barge_in()
                self._reply(conn, {"ok": True, "interrupted": True})
            elif name == "status":
                self._reply(conn, {
                    "ok": True, "playing": self._playing, "alive": self.running,
                })
            elif name == "speak":
                path = str(command.get("path") or "")
                request_id = str(command.get("id") or uuid.uuid4().hex)
                try:
                    started = float(command.get("started") or time.time())
                except (TypeError, ValueError):
                    started = time.time()
                result = self._handle_speak(path, request_id, started)
                self._reply(conn, result)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _reply(conn: socket.socket, payload: dict[str, Any]) -> None:
        try:
            conn.sendall(json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n")
        except OSError:
            pass

    def _handle_speak(self, path: str, request_id: str, started: float) -> dict[str, Any]:
        with self._speak_lock:
            if echo.interrupted_since(started, owner=self.session_key):
                return {"ok": False, "interrupted": True}
            if not self.running:
                return {
                    "ok": False, "interrupted": False, "error": "LISTENER_GONE",
                    "message": self.error or "全双工监听已停止",
                }
            if not Path(path).is_file():
                return {
                    "ok": False, "interrupted": False, "error": "INVALID_PATH",
                    "message": "TTS 音频文件不存在",
                }
            pending: dict[str, Any] = {"event": threading.Event(), "result": None}
            with self._pending_lock:
                self._pending[request_id] = pending
            try:
                with self._write_lock:
                    sent = self._send_command_locked(
                        {"cmd": "speak", "id": request_id, "path": path}
                    )
                if not sent:
                    return {
                        "ok": False, "interrupted": False, "error": "HELPER_GONE",
                        "message": "音频辅助程序已退出",
                    }
                deadline = time.monotonic() + _SPEAK_WAIT_SECONDS
                while True:
                    if pending["event"].wait(0.1):
                        result = pending["result"]
                        if result is not None:
                            return result
                        return {"ok": False, "interrupted": False, "error": "PLAYBACK_FAILED"}
                    if self._stop_event.is_set() or self._proc is None or self._proc.poll() is not None:
                        result = pending["result"]
                        if result is not None:
                            return result
                        return {
                            "ok": False, "interrupted": False, "error": "HELPER_GONE",
                            "message": self.error or "音频辅助程序已退出",
                        }
                    if time.monotonic() >= deadline:
                        with self._write_lock:
                            self._send_command_locked({"cmd": "interrupt"})
                        return {
                            "ok": False, "interrupted": False, "error": "PLAYBACK_TIMEOUT",
                            "message": "等待语音播放完成超时",
                        }
            finally:
                with self._pending_lock:
                    self._pending.pop(request_id, None)

    # -- 原生 helper 通信 ---------------------------------------------------

    def _send_command_locked(self, command: dict[str, Any]) -> bool:
        proc = self._proc
        stream = proc.stdin if proc is not None else None
        if stream is None:
            return False
        try:
            stream.write(json.dumps(command, ensure_ascii=False).encode("utf-8") + b"\n")
            stream.flush()
            return True
        except (OSError, ValueError):
            return False

    def _read_stderr(self) -> None:
        proc = self._proc
        stream = proc.stderr if proc is not None else None
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                with self._stderr_lock:
                    self._stderr_lines.append(line)
                    if len(self._stderr_lines) > 20:
                        del self._stderr_lines[:-20]
        except (OSError, ValueError):
            pass

    def _stderr_tail(self) -> str:
        with self._stderr_lock:
            return self._stderr_lines[-1] if self._stderr_lines else ""

    def _read_stdout(self) -> None:
        proc = self._proc
        stream = proc.stdout if proc is not None else None
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(message, dict):
                    self._handle_event(message)
        except (OSError, ValueError):
            pass
        finally:
            self._on_helper_eof()

    def _watch_audio(self) -> None:
        # 静音也会持续收到 PCM。独立于转写和播放检查，避免主循环等待时漏掉断流。
        while not self._stop_event.wait(0.2):
            if self.error:
                return
            last = self._last_audio_at
            if last is None or time.monotonic() - last < _AUDIO_TIMEOUT_SECONDS:
                continue
            self.error = "全双工麦克风音频流中断，回退旧录音链路"
            self._wake_pending("AUDIO_INPUT_STALLED", self.error)
            self._enqueue(None)
            with self._write_lock:
                self._send_command_locked({"cmd": "quit"})
            return

    def _on_helper_eof(self) -> None:
        if not self._stop_event.is_set() and not self.error:
            detail = self._stderr_tail()
            self.error = detail or "macOS 音频辅助程序已退出"
            self.error_hint = "检查麦克风权限与音频设备；已自动回退旧的录音链路"
        self._ready_event.set()
        self._wake_pending("HELPER_EXITED", self.error or "音频辅助程序已退出")
        self._enqueue(None)

    def _wake_pending(self, code: str, message: str) -> None:
        with self._pending_lock:
            pending_items = list(self._pending.values())
        for pending in pending_items:
            if pending["result"] is None:
                pending["result"] = {
                    "ok": False, "interrupted": False, "error": code, "message": message,
                }
            pending["event"].set()

    def _handle_event(self, message: dict[str, Any]) -> None:
        event = str(message.get("event") or "")
        if event == "ready":
            self._last_audio_at = time.monotonic()
            self._ready_event.set()
        elif event == "audio":
            encoded = message.get("pcm")
            if isinstance(encoded, str) and encoded:
                try:
                    pcm = base64.b64decode(encoded)
                except (ValueError, TypeError):
                    return
                if pcm and len(pcm) % 2 == 0 and not self.error and not self._stop_event.is_set():
                    self._last_audio_at = time.monotonic()
                    self._feed_audio(pcm)
        elif event == "playback_started":
            # 播放有可能恰好从用户说到一半时开始。保留当前整句和不足一帧的起音，
            # 只让播放开始后的音频参与这次插话确认。
            if not self._detector.active:
                self._detector.reset()
            self._work_gate.disarm()
            self._discard_candidates()
            self._continuation_ms = self._barge_gate.confirm_ms if self._detector.speaking else 0
            self._tail_until = 0.0
            self._playback_id = str(message.get("id") or "")
            self._playing = True
            self._barge_gate.arm()
        elif event == "response":
            request_id = str(message.get("id") or "")
            if request_id == self._playback_id:
                self._playback_id = None
                self._playing = False
                if self._barge_gate.armed:
                    self._tail_until = time.monotonic() + echo.TAIL_SECONDS
            result = _parse_response(message)
            with self._pending_lock:
                pending = self._pending.get(request_id)
            if pending is not None and pending["result"] is None:
                pending["result"] = result
                pending["event"].set()
        elif event == "interrupted":
            self._playing = False
            if self._barge_gate.armed:
                self._tail_until = time.monotonic() + echo.TAIL_SECONDS
        elif event == "fatal":
            self.error = str(message.get("message") or message.get("code") or "音频辅助程序启动失败")
            hint = message.get("hint")
            self.error_hint = str(hint) if hint else None
            self._ready_event.set()
            self._wake_pending("HELPER_FATAL", self.error)
            self._enqueue(None)
        elif event == "status":
            self._playing = bool(message.get("playing"))

    def _barge_in(self, *, from_voice: bool = False) -> bool:
        """优先发出停播指令，避免文件锁或磁盘异常阻塞原生节点。"""
        self._playing = False
        with self._write_lock:
            self._send_command_locked({"cmd": "interrupt"})
        try:
            if from_voice:
                self._tail_until = 0.0
                self._barge_gate.disarm()
                self._work_gate.disarm()
                self._generation = self._owned_generation = barge_in.arm(self.session_key)
                self._interrupted_utterance = True
            elif self._barge_gate.armed:
                self._tail_until = time.monotonic() + echo.TAIL_SECONDS
            echo.interrupt(self.session_key)
        except OSError:
            self.error = "无法保存打断状态，回退普通录音。请检查配置目录写权限和磁盘空间"
            self._wake_pending("INTERRUPT_STATE_FAILED", self.error)
            self._enqueue(None)
            return False
        return True

    def _discard_candidates(self) -> None:
        # 仍在等上一句结束时，未确认的播放帧只计静音时间，不把回声交给识别器。
        if self._candidate and self._detector.active:
            self._consume_events(self._detector.feed(bytes(sum(map(len, self._candidate)))))
        self._candidate.clear()

    def _feed_audio(self, pcm: bytes) -> None:
        # 只允许本会话自己的朗读走 AEC 持续收音；其他会话或旧链路朗读时丢弃输入。
        if echo.should_suppress(self.session_key):
            if self._interrupted_utterance:
                # 已经确认的插话不能丢，也不能混入未经回声消除处理的直放音频。
                self._consume_events(self._detector.feed(bytes(len(pcm))))
                return
            if not self._suppressing:
                self._suppressing = True
                self._detector.reset()
                self._work_gate.disarm()
                if self._barge_gate.armed:
                    self._barge_gate.arm()
                self._candidate.clear()
                self._partial = b""
                self._continuation_ms = 0
            return
        if self._suppressing:
            self._suppressing = False
            self._detector.reset()

        if self._tail_until:
            elapsed = time.monotonic() - self._tail_until
            # 尾音窗口内已经开口时，最多多等一个确认窗口，不能直接丢掉起音。
            grace = self._barge_gate.confirm_ms / 1000 if self._barge_gate.has_candidate else 0
            if elapsed >= grace:
                self._tail_until = 0.0
                self._barge_gate.disarm()
                self._discard_candidates()
        data = self._partial + pcm
        size = 16000 * _BARGE_FRAME_MS // 1000 * 2
        offset = 0
        while len(data) - offset >= size:
            frame = data[offset:offset + size]
            offset += size
            playback = self._barge_gate.armed
            if playback:
                # 未确认的播放残响不能进入提前转写或最终转写。
                if self._detector.active and len(self._candidate) == self._candidate.maxlen:
                    self._consume_events(self._detector.feed(bytes(size)))
                confirmed = self._barge_gate.feed(frame)
                # 播放前已经在发音的句子可连续收尾。停播仍需完整的新证据。
                if self._continuation_ms > 0 and self._barge_gate.voiced_frame and not confirmed:
                    self._continuation_ms -= _BARGE_FRAME_MS
                    self._consume_events(self._detector.feed(frame))
                    continue
                self._continuation_ms = 0
                self._candidate.append(frame)
                if not confirmed:
                    if self._detector.active and not self._barge_gate.has_candidate:
                        self._discard_candidates()
                    continue
                if self._playing or barge_in.busy(self.session_key):
                    if not self._barge_in(from_voice=True):
                        return
                else:
                    # 播放结束后的保护期只过滤残响，空闲时开口不取消任何操作。
                    self._barge_gate.disarm()
                    self._tail_until = 0.0
                    self._generation = barge_in.generation(self.session_key)
                frame = b"".join(self._candidate)
                self._candidate.clear()
            events = self._detector.feed(frame)
            if not playback:
                # 朗读可能在用户说话中途开始，不能把这句的音量当成环境底噪。
                if not self._detector.active and not events:
                    self._barge_gate.feed(frame)
                if any(event.kind == "speech_start" for event in events):
                    self._generation = barge_in.generation(self.session_key)
                    if barge_in.busy(self.session_key):
                        self._work_gate.arm()
                if self._work_gate.armed and self._work_gate.feed(frame):
                    if not self._barge_in(from_voice=True):
                        return
                if not self._detector.active:
                    self._work_gate.disarm()
            if playback or self._interrupted_utterance:
                self._detector.accept_interruption()
            self._consume_events(events)
        self._partial = data[offset:]

    def _consume_events(self, events: list[EndpointEvent]) -> None:
        for event in events:
            if event.kind == "speech_start":
                self._early = None
            elif event.kind == "pause":
                if event.pcm and self.on_pause is not None:
                    if self._early is not None:
                        self._early.cancel()
                    self._early = None
                    try:
                        self._early = self.on_pause(event.pcm)
                    except Exception:  # noqa: BLE001 - 提前转写失败不影响最终转写
                        pass
            elif event.kind == "end":
                self._enqueue({
                    "pcm": event.pcm or b"",
                    "reason": event.reason or "silence",
                    "early": self._early if event.reuse_pause else None,
                    "generation": self._generation,
                    "barge_in": self._interrupted_utterance,
                })
                self._interrupted_utterance = False
                self._early = None


__all__ = [
    "CONFIRM_MS",
    "DEFAULT_SESSION_KEY",
    "FullDuplexError",
    "FullDuplexListener",
    "enabled",
    "interrupt_all_listeners",
    "interrupt_listener",
    "listener_available",
    "normalize_session_key",
    "request_interrupt",
    "request_speak",
    "socket_path",
]

