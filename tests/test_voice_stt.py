"""STT 输出清洗：过滤特殊 token、噪音标签与纯噪音文本。"""

from __future__ import annotations

import pytest

from say_pilot.voice.stt import SttConfig, SttError, TranscriptionClient, clean_transcript


def test_clean_transcript_drops_special_tokens_and_noise_only():
    assert clean_transcript("<|speaker:0|> [noise]") == ""
    assert clean_transcript("<|speaker:0|> [咳嗽声]咳咳。[清嗓子]嗯。[咔嚓声]") == ""
    assert clean_transcript("咳咳。") == ""
    assert clean_transcript("[Music] ♪") == ""
    assert clean_transcript("嗯") == ""
    assert clean_transcript("[风声]（键盘敲击声）[keyboard typing]") == ""
    assert clean_transcript("[风声] 把风声调小") == "把风声调小"


def test_clean_transcript_keeps_real_speech_around_noise():
    assert clean_transcript("<|speaker:0|> [咳嗽声] 打开浏览器") == "打开浏览器"
    assert clean_transcript("[noise] 帮我把音量调到三十") == "帮我把音量调到三十"
    assert clean_transcript("打开浏览器，[noise]") == "打开浏览器"
    assert clean_transcript("正常句子。") == "正常句子。"
    assert clean_transcript("嗯，打开浏览器") == "嗯，打开浏览器"
    assert clean_transcript("[1] 打开设置") == "[1] 打开设置"


def test_repeated_filler_with_and_without_a_command():
    filler = "嗯" * 100 + "，咳咳，哈欠，咔嚓嚓"
    assert clean_transcript(filler) == ""
    command = filler + "，接着说"
    assert clean_transcript(command) == command


def test_transcription_client_cleans_api_native_and_fallback_results(monkeypatch):
    from say_pilot.voice import macos_speech

    monkeypatch.setattr(macos_speech, "available", lambda: True)
    api_client = TranscriptionClient(SttConfig(provider="api"))
    monkeypatch.setattr(api_client, "_transcribe_api", lambda *a, **k: "<|speaker:0|> [noise]")
    assert api_client.transcribe(b"\x00\x01") == ""
    assert api_client.last_provider == "api"

    native_client = TranscriptionClient(SttConfig(provider="macos_native"))

    class Native:
        def transcribe(self, *args, **kwargs):
            return "<|speaker:0|> [咳嗽声] 打开浏览器"

    monkeypatch.setattr(native_client, "_native_client", lambda: Native())
    assert native_client.transcribe(b"\x00\x01") == "打开浏览器"
    assert native_client.last_provider == "macos_native"

    fallback_client = TranscriptionClient(SttConfig(provider="auto"))

    class Broken:
        def transcribe(self, *args, **kwargs):
            raise SttError("native failed")

    monkeypatch.setattr(fallback_client, "_native_client", lambda: Broken())
    monkeypatch.setattr(
        fallback_client, "_transcribe_api",
        lambda *a, **k: "<|speaker:0|> [咳嗽声]咳咳。",
    )
    assert fallback_client.transcribe(b"\x00\x01") == ""
    assert fallback_client.last_provider == "api_fallback"


def test_transcription_failure_does_not_report_previous_route(monkeypatch):
    client = TranscriptionClient(SttConfig(provider="api"))
    client.last_provider = "macos_native"

    def fail(*args):
        raise SttError("失败")

    monkeypatch.setattr(client, "_transcribe_api", fail)
    with pytest.raises(SttError):
        client.transcribe(b"test")
    assert client.last_provider == "api"
    assert client.transcribe(b"") == "" and client.last_provider is None
