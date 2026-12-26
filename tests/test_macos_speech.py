"""macOS Speech 辅助程序的 provider 选择、回退与 JSON 解析。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from say_pilot.voice import macos_speech
from say_pilot.voice.stt import SttConfig, SttError, TranscriptionClient


@pytest.fixture(autouse=True)
def isolated_speech_helper_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SAY_PILOT_SPEECH_HELPER_DIR", str(tmp_path / "speech-helper"))


def test_native_unavailable_on_windows(monkeypatch):
    monkeypatch.setattr(macos_speech.sys, "platform", "win32")
    assert macos_speech.available() is False
    with pytest.raises(SttError) as exc_info:
        macos_speech.MacOSSpeechClient().transcribe(b"\x00\x01")
    assert "api" in (exc_info.value.hint or "")


def test_auto_uses_native_on_macos_and_falls_back_to_api(monkeypatch):
    monkeypatch.setattr(macos_speech, "available", lambda: True)
    client = TranscriptionClient(SttConfig(provider="auto"))
    assert client._effective_provider() == "macos_native"

    calls = []

    class Native:
        def transcribe(self, pcm, sample_rate=16000, language=None):
            calls.append("native")
            raise SttError("native failed")

    monkeypatch.setattr(client, "_native_client", lambda: Native())
    monkeypatch.setattr(client, "_transcribe_api", lambda pcm, sample_rate=16000, language=None: "api ok")
    assert client.transcribe(b"\x00\x01") == "api ok"
    assert calls == ["native"]


def test_macos_native_falls_back_to_api_and_reports_both_errors(monkeypatch):
    class Native:
        def transcribe(self, pcm, sample_rate=16000, language=None):
            raise SttError("native failed", "native hint")

    client = TranscriptionClient(SttConfig(provider="macos_native"))
    monkeypatch.setattr(client, "_native_client", lambda: Native())
    monkeypatch.setattr(
        client, "_transcribe_api",
        lambda pcm, sample_rate=16000, language=None: (_ for _ in ()).throw(SttError("api failed")),
    )
    with pytest.raises(SttError) as exc_info:
        client.transcribe(b"\x00\x01")
    assert "native failed" in str(exc_info.value)
    assert "api failed" in str(exc_info.value)
    assert exc_info.value.hint == "native hint"


def test_api_provider_never_calls_native(monkeypatch):
    client = TranscriptionClient(SttConfig(provider="api"))
    monkeypatch.setattr(client, "_native_client", lambda: (_ for _ in ()).throw(AssertionError("native")))
    monkeypatch.setattr(client, "_transcribe_api", lambda pcm, sample_rate=16000, language=None: "api ok")
    assert client.transcribe(b"\x00\x01") == "api ok"


@pytest.mark.parametrize(
    ("stdout", "stderr", "code", "error"),
    [
        ('{"ok":true,"text":"你好","locale":"zh-CN"}\n', "", 0, None),
        ('{"ok":false,"error":"PERMISSION_DENIED","message":"未授权"}\n', "", 1, "PERMISSION_DENIED"),
        ('{"ok":false,"error":"TIMEOUT","message":"超时"}\n', "", 1, "TIMEOUT"),
        ('{"ok":true,"text":""}\n', "", 0, None),
    ],
)
def test_run_helper_parses_success_and_error_payloads(tmp_path, stdout, stderr, code, error):
    out = tmp_path / "out.json"
    err = tmp_path / "err.log"
    out.write_text(stdout, encoding="utf-8")
    err.write_text(stderr, encoding="utf-8")

    payload = macos_speech._read_helper_payload(out, err)
    if code:
        assert payload["ok"] is False
        assert payload["error"] == error
        assert macos_speech._error_from_payload(payload).hint
    else:
        assert payload["ok"] is True
        assert payload.get("text", "") in ("你好", "")


def test_read_helper_payload_reports_missing_json(tmp_path):
    out = tmp_path / "out.json"
    err = tmp_path / "err.log"
    err.write_text("dyld: missing library\n", encoding="utf-8")
    payload = macos_speech._read_helper_payload(out, err)
    assert payload["ok"] is False
    assert payload["error"] == "HELPER_FAILED"
    assert "dyld" in payload["message"]


def test_run_helper_invokes_open_with_stdout_stderr_files(monkeypatch, tmp_path):
    app = tmp_path / "Helper.app"
    monkeypatch.setattr(macos_speech, "ensure_helper", lambda: app)
    monkeypatch.setattr(macos_speech.shutil, "which", lambda name: "/usr/bin/open")
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        out = Path(cmd[cmd.index("--stdout") + 1])
        out.write_text('{"ok":true,"text":"你好"}\n', encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(macos_speech.subprocess, "run", fake_run)
    payload = macos_speech._run_helper(["transcribe", "x.wav", "zh"], timeout_s=5)
    assert payload["ok"] is True and payload["text"] == "你好"
    assert seen["cmd"][:5] == ["/usr/bin/open", "-n", "-W", "-a", str(app)]
    assert "--args" in seen["cmd"]
    assert seen["cmd"][-2:] == ["--parent-pid", str(os.getpid())]


def test_concurrent_transcriptions_serialize_speech_helper_calls(monkeypatch, tmp_path):
    monkeypatch.setattr(macos_speech.sys, "platform", "darwin")
    monkeypatch.setattr(macos_speech, "ensure_helper", lambda: tmp_path / "Helper.app")
    monkeypatch.setattr(macos_speech.shutil, "which", lambda name: "/usr/bin/open")

    guard = threading.Lock()
    active = 0
    peak = 0
    entered = threading.Event()
    release = threading.Event()

    def fake_run(cmd, **kwargs):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        entered.set()
        release.wait(timeout=1.0)
        out = Path(cmd[cmd.index("--stdout") + 1])
        out.write_text('{"ok":true,"text":"并发成功"}\n', encoding="utf-8")
        with guard:
            active -= 1
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(macos_speech.subprocess, "run", fake_run)
    client = macos_speech.MacOSSpeechClient(timeout_s=2.0)
    results = []
    errors = []

    def transcribe() -> None:
        try:
            results.append(client.transcribe(b"\x00\x01" * 80, 16000, "zh"))
        except Exception as exc:  # noqa: BLE001 - 测试需要拿到线程内异常
            errors.append(exc)

    first = threading.Thread(target=transcribe)
    first.start()
    assert entered.wait(timeout=1.0)
    second = threading.Thread(target=transcribe)
    second.start()
    time.sleep(0.15)
    release.set()
    first.join(timeout=2.0)
    second.join(timeout=2.0)

    assert not first.is_alive() and not second.is_alive()
    assert not errors
    assert results == ["并发成功", "并发成功"]
    assert peak == 1


def test_macos_transcribe_retries_once_after_busy_error(monkeypatch):
    monkeypatch.setattr(macos_speech.sys, "platform", "darwin")
    monkeypatch.setattr(macos_speech.time, "sleep", lambda _seconds: None)
    responses = iter([
        {"ok": False, "error": "RECOGNITION_FAILED",
         "message": "macOS 语音识别失败：(kAFAssistantErrorDomain error 209.)"},
        {"ok": True, "text": "重试成功"},
    ])
    calls = []

    def fake_run(args, timeout_s):
        calls.append(args)
        return next(responses)

    monkeypatch.setattr(macos_speech, "_run_helper", fake_run)
    assert macos_speech.MacOSSpeechClient(timeout_s=2.0).transcribe(
        b"\x00\x01" * 80, 16000, "zh"
    ) == "重试成功"
    assert len(calls) == 2


@pytest.mark.skipif(os.name != "posix", reason="文件锁仅在 POSIX 平台启用")
def test_helper_lock_blocks_another_process():
    lock_path = macos_speech.helper_root() / ".helper-call.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    code = (
        "import fcntl, time\n"
        f"guard = open({str(lock_path)!r}, 'a')\n"
        "fcntl.flock(guard, fcntl.LOCK_EX)\n"
        "print('locked', flush=True)\n"
        "time.sleep(0.35)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        started = time.monotonic()
        with macos_speech._serialized_helper_call():
            elapsed = time.monotonic() - started
    finally:
        process.wait(timeout=3.0)
    assert elapsed >= 0.2


def test_native_status_normalizes_authorization(monkeypatch):
    monkeypatch.setattr(macos_speech, "available", lambda: True)
    monkeypatch.setattr(
        macos_speech, "_run_helper",
        lambda args, timeout_s: {"ok": True, "authorization": "authorized", "locale": "zh-CN",
                                 "language_supported": True, "_returncode": 0},
    )
    info = macos_speech.native_status("zh")
    assert info["available"] is True
    assert info["authorization"] == "authorized"
    assert info["language_supported"] is True


def test_warm_up_does_not_block_and_runs_in_background(monkeypatch):
    calls = []
    monkeypatch.setattr(macos_speech.sys, "platform", "darwin")
    monkeypatch.setattr(macos_speech, "_run_helper", lambda args, timeout_s: calls.append(args) or {"ok": True})
    client = macos_speech.MacOSSpeechClient()
    client.warm_up()
    for _ in range(100):
        if calls:
            break
        import time
        time.sleep(0.01)
    assert calls == [["authorize"]]


def test_native_build_command_compiles_and_reports_status(monkeypatch, capsys):
    from say_pilot.voice import __main__ as voice_cli

    compiled = Path("/tmp/helper/say-pilot-speech-helper.app")
    monkeypatch.setattr(macos_speech, "ensure_helper", lambda: compiled)
    monkeypatch.setattr(
        macos_speech, "native_status",
        lambda language="": {
            "available": True,
            "authorization": "authorized",
            "helper": str(compiled),
            "locale": "zh-CN",
            "language_supported": True,
        },
    )
    code = voice_cli.main(["native-build", "--language", "zh"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["ok"] is True
    assert out["helper"] == str(compiled)
    assert out["authorization"] == "authorized"
    assert out["language_supported"] is True
