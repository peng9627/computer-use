"""仅用模拟播放器和内存音频检查 macOS 原生实现，不打开设备。"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("clang"), reason="需要 macOS SDK")
def test_native_audio_offline(tmp_path):
    source = Path(__file__).with_name("native_audio_checks.m")
    binary = tmp_path / "native-audio-checks"
    subprocess.run([
        "clang", "-fobjc-arc", "-fblocks", "-mmacosx-version-min=10.15",
        "-Wall", "-Wextra", "-framework", "Foundation", "-framework", "AVFoundation",
        str(source), "-o", str(binary),
    ], check=True, timeout=60)
    subprocess.run([str(binary)], check=True, timeout=10)
