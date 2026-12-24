"""命令行入口：``python -m say_pilot.voice``（也有 ``say-pilot-voice``）。

子命令：

* ``listen``（默认）—— 从麦克风或 ``--file x.wav`` 录一句 → 转写 →
  本地快命令；``--agent`` 时未命中交给 OpenAI 兼容模型继续做。
* ``check``    —— 打印麦克风 / 转写 / 模型配置是否就绪（绝不显示密钥）。
* ``native-build`` —— 编译 macOS Speech 辅助程序并报告授权状态。
* ``devices``  —— 列出输入设备。
* ``widget``   —— 打开置顶悬浮按钮，手动开始 / 暂停连续语音输入。
* ``auto``     —— 后台连续监听：每句话转写后经 ``codex queue`` 送进当前会话。
* ``auto-status`` / ``auto-stop`` —— 查看或结束后台监听守护进程。
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ..plugin_config import ConfigError, describe_config
from .capture import (
    MicError,
    list_input_devices,
    read_wav,
    resample_pcm16,
    sounddevice_available,
)
from .endpoint import CONTINUOUS_MAX_SECONDS
from .pipeline import VoiceSession, dispatch_transcript, listen_once
from .session import session_key_for
from .stt import SttConfig, SttError, TranscriptionClient
from .tts import TtsConfig, speak

_INSTALL_HINT = "pip install 'say-pilot[voice]'（或 pip install sounddevice）"


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _parse_device(raw: str | None) -> int | str | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def command_check() -> dict[str, Any]:
    stt = SttConfig.from_env()
    tts = TtsConfig.from_env()
    mic = sounddevice_available()
    try:
        from .macos_speech import native_status

        native = native_status(stt.language)
    except Exception:  # noqa: BLE001 - 原生状态探测失败不阻断 check
        native = {"available": False, "authorization": "unavailable"}
    try:
        active_provider = TranscriptionClient(stt).effective_provider()
    except SttError:
        active_provider = "api"
    return {
        "platform": sys.platform,
        "microphone": {
            "sounddevice": mic,
            "hint": None if mic else _INSTALL_HINT,
        },
        "config": describe_config(),
        "stt": stt.public_dict(),
        "stt_active_provider": active_provider,
        "stt_native": native,
        "tts": tts.public_dict(),
        "usage": {
            "transcribe_file": "python -m say_pilot.voice listen --file speech.wav",
            "voice_drive": "python -m say_pilot.voice listen --execute",
            "voice_widget": "say-pilot-voice widget",
            "voice_agent": "python -m say_pilot.voice listen --agent",
            "text_agent": "python -m say_pilot.agent --text \"...\"",
        },
    }


def command_devices() -> dict[str, Any]:
    if not sounddevice_available():
        return {"sounddevice": False, "devices": [], "hint": _INSTALL_HINT}
    try:
        devices = list_input_devices()
    except MicError as e:
        return {"sounddevice": True, "devices": [], "error": str(e), "hint": e.hint}
    return {"sounddevice": True, "devices": devices}


def command_native_build(language: str | None = None) -> dict[str, Any]:
    """编译 macOS Speech 辅助程序并返回路径与授权状态。"""
    from . import macos_speech

    app = macos_speech.ensure_helper()
    info = macos_speech.native_status(language or "")
    info["helper"] = str(app)
    info["ok"] = True
    return info


def command_listen(args: argparse.Namespace) -> dict[str, Any]:
    from ..mcp_server import SayPilot

    cfg = SttConfig.from_env(base_url=args.stt_url, model=args.stt_model, language=args.language)
    session = VoiceSession(TranscriptionClient(cfg), language=args.language)
    try:
        execute = bool(args.execute or args.agent)
        cu = SayPilot()
        if args.file:
            pcm, rate = read_wav(args.file)
            pcm = resample_pcm16(pcm, rate, session.sample_rate)
            text = session.transcribe(pcm)
            if not text:
                result: dict[str, Any] = {
                    "ok": False, "error": "NO_SPEECH", "source": args.file,
                    "hint": "转写结果为空；确认 WAV 里有清晰人声",
                }
            elif not execute:
                result = {
                    "ok": True, "transcript": text, "matched": False,
                    "needs_model": True, "source": args.file,
                }
            else:
                result = dispatch_transcript(cu, text, allow_risky=False)
                result["source"] = args.file
        else:
            result = listen_once(
                cu, session=session, max_seconds=args.seconds,
                device=_parse_device(args.device), execute=execute, allow_risky=False,
            )

        if args.agent and result.get("needs_model") and result.get("transcript"):
            from ..agent.llm import LLMConfig
            from ..agent.loop import Agent

            llm_cfg = LLMConfig.from_env()
            if not llm_cfg.configured():
                result["agent"] = {
                    "ok": False, "error": "LLM_NOT_CONFIGURED",
                    "message": "没有可用的模型配置",
                    "hint": "设置 SAY_PILOT_LLM_API_KEY / SAY_PILOT_LLM_BASE_URL / "
                            "SAY_PILOT_LLM_MODEL；本地模型可省 key",
                    "llm": llm_cfg.public_dict(),
                }
            else:
                result["agent"] = Agent(cu, max_rounds=args.max_rounds).run(
                    str(result["transcript"])
                )
            if isinstance(result["agent"], dict) and result["agent"].get("ok") is False:
                result["ok"] = False
                result.setdefault("error", result["agent"].get("error"))

        if args.speak:
            agent_out = result.get("agent")
            spoken = ""
            if isinstance(agent_out, dict) and agent_out.get("answer"):
                spoken = str(agent_out["answer"])
            elif result.get("transcript"):
                spoken = str(result["transcript"])
            if spoken:
                result["spoken"] = speak(spoken)
        return result
    finally:
        session.close()


def command_widget(args: argparse.Namespace) -> dict[str, Any]:
    from ..mcp_server import SayPilot

    try:
        if getattr(args, "panel", False):
            from .widget import VoicePanel

            app = VoicePanel(
                language=args.language,
                managed=bool(getattr(args, "managed", False)),
            )
        else:
            from .widget import FloatingVoiceWidget

            app = FloatingVoiceWidget(
                SayPilot(), max_seconds=float(args.seconds),
                language=args.language, execute=bool(args.execute),
                managed=bool(getattr(args, "managed", False)),
                session_key=getattr(args, "session_key", None),
                session_label=getattr(args, "session_label", None),
            )
        app.run()
    except Exception as e:  # noqa: BLE001 - CLI 统一返回可读错误
        return {
            "ok": False, "error": type(e).__name__, "message": str(e),
            "hint": "需要带 Tk 的 Python（Windows 官方安装包默认包含；macOS 可装 python-tk）",
        }
    return {"ok": True, "widget": "closed"}


def command_auto(args: argparse.Namespace) -> dict[str, Any]:
    from .auto import run_auto
    from .full_duplex import enabled

    return run_auto(
        args.thread,
        language=args.language,
        max_seconds=float(args.seconds),
        device=_parse_device(args.device),
        parent_pid=args.parent_pid,
        session_key=getattr(args, "session_key", None) or session_key_for(args.thread),
        project=getattr(args, "project", None),
        full_duplex=enabled(),
    )


def command_auto_status(
    session_key: str | None = None, *, thread_id: str | None = None,
) -> dict[str, Any]:
    from .auto import status

    if thread_id:
        return status(session_key or session_key_for(thread_id), thread_id=thread_id)
    return status(session_key)


def command_auto_stop(
    session_key: str | None = None,
    *,
    all_sessions: bool = False,
    thread_id: str | None = None,
) -> dict[str, Any]:
    from .auto import stop, stop_all

    if thread_id:
        return stop(session_key or session_key_for(thread_id), thread_id=thread_id)
    return stop_all() if all_sessions else stop(session_key)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="say-pilot-voice",
        description="语音输入驱动桌面操作：本地快命令直通，复杂句子交给模型。",
    )
    sub = parser.add_subparsers(dest="command")

    listen = sub.add_parser("listen", help="录一句（或 --file 读 WAV）并处理")
    listen.add_argument("--file", help="读取单声道 16-bit WAV 而不是麦克风")
    listen.add_argument("--seconds", type=float, default=15.0, help="最长录音秒数（默认 15）")
    listen.add_argument("--language", help="转写语言，如 zh / en；默认由服务端自动识别")
    listen.add_argument("--stt-url", help="覆盖 SAY_PILOT_STT_BASE_URL")
    listen.add_argument("--stt-model", help="覆盖 SAY_PILOT_STT_MODEL")
    listen.add_argument("--execute", action="store_true", help="命中本地快命令时真的执行")
    listen.add_argument("--agent", action="store_true", help="未命中快命令时交给模型 agent 继续")
    listen.add_argument("--speak", action="store_true", help="按 TTS 配置朗读结果 / 转写")
    listen.add_argument("--device", help="输入设备序号或名称（先看 devices 子命令）")
    listen.add_argument("--max-rounds", type=int, default=12, help="--agent 的模型轮数上限")

    sub.add_parser("check", help="打印麦克风 / 转写 / 模型配置是否就绪")
    native_build = sub.add_parser(
        "native-build", help="编译 macOS Speech 辅助程序并报告授权状态"
    )
    native_build.add_argument("--language", help="检查支持的语言，如 zh / en")
    sub.add_parser("devices", help="列出输入设备")

    widget = sub.add_parser("widget", help="打开悬浮按钮：手动开始 / 暂停连续语音输入")
    widget.add_argument("--seconds", type=float, default=CONTINUOUS_MAX_SECONDS,
                        help="单句最长监听秒数（默认 %(default)g）")
    widget.add_argument("--language", help="转写语言，如 zh / en")
    widget.add_argument(
        "--execute", action="store_true",
        help="命中本地快命令时执行（默认只转写并复制到剪贴板）",
    )
    widget.add_argument("--managed", action="store_true", help=argparse.SUPPRESS)
    widget.add_argument("--panel", action="store_true", help=argparse.SUPPRESS)
    widget.add_argument("--session-key", help=argparse.SUPPRESS)
    widget.add_argument("--session-label", help=argparse.SUPPRESS)

    auto = sub.add_parser("auto", help="后台连续监听：每句话送进当前 Codex 会话")
    auto.add_argument("--thread", required=True, help="目标会话 id（Codex thread uuid）")
    auto.add_argument("--language", help="转写语言，如 zh / en")
    auto.add_argument("--seconds", type=float, default=CONTINUOUS_MAX_SECONDS,
                      help="单句最长秒数（默认 %(default)g）")
    auto.add_argument("--device", help="输入设备序号或名称（先看 devices 子命令）")
    auto.add_argument("--parent-pid", type=int, help=argparse.SUPPRESS)
    auto.add_argument("--session-key", help=argparse.SUPPRESS)
    auto.add_argument("--project", help=argparse.SUPPRESS)

    auto_status = sub.add_parser("auto-status", help="查看后台语音监听状态")
    auto_status.add_argument("--session-key", help="只看指定会话")
    auto_status.add_argument("--thread", help="查看指定 thread 的监听状态")
    auto_stop = sub.add_parser("auto-stop", help="结束后台语音监听")
    target = auto_stop.add_mutually_exclusive_group()
    target.add_argument("--session-key", help="只停指定会话")
    target.add_argument("--thread", help="结束指定 thread 的监听")
    target.add_argument("--all", action="store_true", help="停止所有会话的监听")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        raw = ["listen"]
    elif raw[0].startswith("-") and raw[0] not in ("-h", "--help"):
        raw = ["listen", *raw]
    args = _build_parser().parse_args(raw)
    try:
        if args.command == "check":
            out = command_check()
        elif args.command == "native-build":
            out = command_native_build(args.language)
        elif args.command == "devices":
            out = command_devices()
        elif args.command == "widget":
            out = command_widget(args)
        elif args.command == "auto":
            out = command_auto(args)
        elif args.command == "auto-status":
            out = command_auto_status(args.session_key, thread_id=args.thread)
        elif args.command == "auto-stop":
            out = command_auto_stop(
                getattr(args, "session_key", None),
                all_sessions=bool(getattr(args, "all", False)),
                thread_id=args.thread,
            )
        else:
            out = command_listen(args)
    except (MicError, SttError, ConfigError) as e:
        out = {
            "ok": False, "error": type(e).__name__, "message": str(e),
            "hint": getattr(e, "hint", None),
        }
        _print_json(out)
        return 1
    _print_json(out)
    return 0 if out.get("ok", True) is not False else 1


if __name__ == "__main__":
    sys.exit(main())
