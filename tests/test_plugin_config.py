"""插件级语音配置：路径、优先级、错误边界与 TTS 音色接线。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from say_pilot import plugin_config
from say_pilot.plugin_config import ConfigError, config_path, load_config
from say_pilot.voice import __main__ as voice_cli
from say_pilot.voice import tts as tts_mod
from say_pilot.voice.stt import DEFAULT_BASE_URL, SttConfig
from say_pilot.voice.tts import TtsConfig


_SETTING_KEYS = (
    "SAY_PILOT_STT_PROVIDER",
    "SAY_PILOT_STT_BASE_URL",
    "SAY_PILOT_STT_API_KEY",
    "SAY_PILOT_STT_MODEL",
    "SAY_PILOT_STT_LANGUAGE",
    "SAY_PILOT_TTS_PROVIDER",
    "SAY_PILOT_TTS_VOICE",
    "SAY_PILOT_TTS_API_VOICE",
    "SAY_PILOT_TTS_BASE_URL",
    "SAY_PILOT_TTS_API_KEY",
    "SAY_PILOT_TTS_MODEL",
)


@pytest.fixture(autouse=True)
def _clean_config_env(monkeypatch):
    for name in (*_SETTING_KEYS, "SAY_PILOT_CONFIG", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.delenv(name, raising=False)


def test_config_path_uses_user_directory_on_macos_and_windows(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(plugin_config.sys, "platform", "darwin")
    expected_mac = tmp_path / ".config" / "say-pilot" / "say-pilot.conf"
    assert config_path() == expected_mac

    appdata = tmp_path / "Roaming"
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setattr(plugin_config.sys, "platform", "win32")
    assert config_path() == appdata / "say-pilot" / "say-pilot.conf"

    custom = tmp_path / "custom" / "voice.conf"
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(custom))
    assert config_path() == custom


def test_config_file_is_read_and_precedence_is_arg_env_file_default(monkeypatch, tmp_path):
    path = tmp_path / "say-pilot.conf"
    path.write_text(
        'SAY_PILOT_STT_PROVIDER = "macos_native"\n'
        'SAY_PILOT_STT_BASE_URL = "https://stt.example.test/v1"\n'
        'SAY_PILOT_STT_API_KEY = "file-test-key"\n'
        'SAY_PILOT_STT_MODEL = "whisper-from-file"\n'
        'SAY_PILOT_STT_LANGUAGE = "zh"\n'
        'SAY_PILOT_TTS_VOICE = "Tingting"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))

    cfg = SttConfig.from_env()
    assert cfg.provider == "macos_native"
    assert cfg.base_url == "https://stt.example.test/v1"
    assert cfg.api_key == "file-test-key"
    assert cfg.model == "whisper-from-file"
    assert cfg.language == "zh"
    assert TtsConfig.from_env().voice == "Tingting"

    monkeypatch.setenv("SAY_PILOT_STT_MODEL", "whisper-from-env")
    assert SttConfig.from_env().model == "whisper-from-env"
    assert SttConfig.from_env(model="whisper-from-arg").model == "whisper-from-arg"
    assert SttConfig.from_env(api_key="").api_key == ""

    monkeypatch.setenv("SAY_PILOT_STT_PROVIDER", "auto")
    assert SttConfig.from_env().provider == "auto"
    assert SttConfig.from_env(provider="api").provider == "api"

    public = load_config().public_dict()
    blob = json.dumps(public, ensure_ascii=False)
    assert str(path) in blob and "file-test-key" not in blob


def test_missing_file_keeps_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "missing.conf"))
    cfg = SttConfig.from_env()
    assert cfg.provider == "api"
    assert cfg.base_url == DEFAULT_BASE_URL
    assert TtsConfig.from_env().voice == ""


def test_invalid_stt_provider_is_rejected_without_leaking_value(monkeypatch, tmp_path):
    path = tmp_path / "say-pilot.conf"
    path.write_text('SAY_PILOT_STT_PROVIDER = "secret-provider"\n', encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))

    with pytest.raises(ConfigError) as exc_info:
        SttConfig.from_env()
    assert "api、macos_native 或 auto" in (exc_info.value.hint or "")


def test_invalid_toml_reports_path_without_leaking_file_contents(monkeypatch, tmp_path):
    path = tmp_path / "say-pilot.conf"
    path.write_text('SAY_PILOT_STT_BASE_URL = "https://secret.example/v1\n', encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))

    with pytest.raises(ConfigError) as exc_info:
        load_config()
    message = str(exc_info.value)
    assert str(path) in message
    assert "https://secret.example" not in message


def test_llm_keys_are_rejected_by_plugin_config(monkeypatch, tmp_path):
    path = tmp_path / "say-pilot.conf"
    path.write_text('SAY_PILOT_LLM_API_KEY = "host-agent-secret"\n', encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))

    with pytest.raises(ConfigError) as exc_info:
        load_config()
    assert "SAY_PILOT_LLM_API_KEY" in str(exc_info.value)
    assert "host-agent-secret" not in str(exc_info.value)
    assert "宿主 agent" in (exc_info.value.hint or "")


def test_voice_check_reports_config_path_and_tts_without_leaking_key(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "say-pilot.conf"
    path.write_text(
        'SAY_PILOT_STT_API_KEY = "check-test-secret"\n'
        'SAY_PILOT_TTS_VOICE = "Tingting"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))

    code = voice_cli.main(["check"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["config"]["path"] == str(path) and out["config"]["exists"] is True
    assert out["tts"]["voice"] == "Tingting"
    assert "check-test-secret" not in json.dumps(out, ensure_ascii=False)


def test_voice_cli_malformed_config_is_structured_json(monkeypatch, tmp_path, capsys):
    path = tmp_path / "say-pilot.conf"
    path.write_text("not valid toml ===", encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))

    code = voice_cli.main(["check"])
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and out["error"] == "ConfigError"
    assert str(path) in out["message"]


def test_macos_tts_uses_voice_from_plugin_config(monkeypatch, tmp_path):
    path = tmp_path / "say-pilot.conf"
    path.write_text('SAY_PILOT_TTS_VOICE = "Tingting"\n', encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    monkeypatch.setattr(tts_mod.sys, "platform", "darwin")
    monkeypatch.setattr(tts_mod.shutil, "which", lambda name: "/usr/bin/say")
    seen = {}

    class Proc:
        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        return Proc()

    monkeypatch.setattr(tts_mod.subprocess, "Popen", fake_popen)
    assert tts_mod.speak("你好") is True
    assert seen["cmd"] == ["/usr/bin/say", "-v", "Tingting", "你好"]


def test_windows_tts_selects_voice_from_plugin_config(monkeypatch, tmp_path):
    path = tmp_path / "say-pilot.conf"
    path.write_text('SAY_PILOT_TTS_VOICE = "Microsoft Huihui Desktop"\n', encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    monkeypatch.setattr(tts_mod.sys, "platform", "win32")
    monkeypatch.setattr(
        tts_mod.shutil, "which", lambda name: "powershell" if name == "powershell" else None
    )
    seen = {}

    class Proc:
        def poll(self):
            return 0

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs["env"]
        return Proc()

    monkeypatch.setattr(tts_mod.subprocess, "Popen", fake_popen)
    assert tts_mod.speak("你好") is True
    assert "SelectVoice" in seen["cmd"][-1]
    assert seen["env"]["SAY_PILOT_SAY_VOICE"] == "Microsoft Huihui Desktop"
