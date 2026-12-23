"""插件级语音配置：用户目录中的 ``computer-use-mcp.conf``。

这里只保存 STT 与 TTS 设置。任务规划使用宿主 agent 自己的模型，
因此模型地址、模型名与密钥不属于插件配置。

读取顺序：同名环境变量 → 配置文件 → 默认值。调用参数的优先级由各
``from_env`` 方法处理。配置文件使用 TOML 的顶层键值语法，扩展名保持
``.conf``，便于多个 agent 共用同一个由本插件自行管理的位置。
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_FILENAME = "computer-use-mcp.conf"
ENV_CONFIG = "COMPUTER_USE_CONFIG"

ALLOWED_KEYS = frozenset({
    "COMPUTER_USE_STT_PROVIDER",
    "COMPUTER_USE_STT_BASE_URL",
    "COMPUTER_USE_STT_API_KEY",
    "COMPUTER_USE_STT_MODEL",
    "COMPUTER_USE_STT_LANGUAGE",
    "COMPUTER_USE_TTS_PROVIDER",
    "COMPUTER_USE_TTS_VOICE",
    "COMPUTER_USE_TTS_API_VOICE",
    "COMPUTER_USE_TTS_BASE_URL",
    "COMPUTER_USE_TTS_API_KEY",
    "COMPUTER_USE_TTS_MODEL",
    "COMPUTER_USE_VOICE_REPLY_HINT",
})


class ConfigError(RuntimeError):
    """插件配置文件无法读取或格式错误；消息不包含配置值。"""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

    def to_dict(self) -> dict[str, str]:
        out = {"error": "ConfigError", "message": str(self)}
        if self.hint:
            out["hint"] = self.hint
        return out


def user_config_dir() -> Path:
    """语音插件的用户配置目录，不依赖任何 agent 的私有目录。"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
        if base:
            return Path(base).expanduser() / "computer-use"
        return Path.home() / "AppData" / "Roaming" / "computer-use"
    if sys.platform != "darwin":
        base = os.environ.get("XDG_CONFIG_HOME")
        if base:
            return Path(base).expanduser() / "computer-use"
    return Path.home() / ".config" / "computer-use"


def default_config_path() -> Path:
    return user_config_dir() / CONFIG_FILENAME


def config_path() -> Path:
    """配置文件路径；``COMPUTER_USE_CONFIG`` 可指向任意位置。"""
    override = os.environ.get(ENV_CONFIG, "").strip()
    if override:
        return Path(override).expanduser()
    return default_config_path()


@dataclass(frozen=True)
class PluginConfig:
    path: Path
    exists: bool
    values: dict[str, str]

    def get(self, name: str, default: str = "") -> str:
        """取一个设置：非空环境变量优先，其次配置文件，最后默认值。"""
        env_value = os.environ.get(name)
        if env_value is not None and env_value.strip():
            return env_value.strip()
        return self.values.get(name, default)

    def public_dict(self) -> dict[str, object]:
        """可安全打印的元数据：只显示路径与是否存在，不显示配置值。"""
        return {
            "path": str(self.path),
            "exists": self.exists,
            "overridden_by_env": bool(os.environ.get(ENV_CONFIG, "").strip()),
        }


def _line_column(message: str) -> str:
    match = re.search(r"line (\d+), column (\d+)", message)
    if not match:
        return ""
    return f"第 {match.group(1)} 行、第 {match.group(2)} 列"


def load_config(path: str | Path | None = None) -> PluginConfig:
    """读取并校验配置文件；文件不存在时返回空配置。"""
    selected = Path(path).expanduser() if path is not None else config_path()
    try:
        raw = selected.read_bytes()
    except FileNotFoundError:
        return PluginConfig(path=selected, exists=False, values={})
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise ConfigError(
            f"无法读取语音插件配置 {selected}：{reason}",
            "检查文件权限；也可以用 COMPUTER_USE_CONFIG 指向另一个可读文件",
        ) from exc

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(
            f"语音插件配置不是 UTF-8 文本：{selected}",
            "用 UTF-8 保存 computer-use-mcp.conf",
        ) from exc

    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        where = _line_column(str(exc))
        suffix = f"（{where}）" if where else ""
        raise ConfigError(
            f"语音插件配置格式错误{suffix}：{selected}",
            "使用顶层 KEY = \"value\" 语法；字符串要加引号，完整示例见技能文档",
        ) from exc

    unknown = sorted(set(data) - ALLOWED_KEYS)
    if unknown:
        raise ConfigError(
            "语音插件配置包含不支持的配置项：" + ", ".join(unknown),
            "computer-use-mcp.conf 只配置 STT/TTS；LLM 使用宿主 agent 自己的模型",
        )

    values: dict[str, str] = {}
    for key in sorted(data):
        value = data[key]
        if not isinstance(value, str):
            raise ConfigError(
                f"配置项 {key} 必须是字符串",
                "字符串请用双引号括起来，例如 COMPUTER_USE_STT_LANGUAGE = \"zh\"",
            )
        values[key] = value.strip()
    return PluginConfig(path=selected, exists=True, values=values)


def describe_config() -> dict[str, object]:
    path = config_path()
    return {
        "path": str(path),
        "exists": path.is_file(),
        "overridden_by_env": bool(os.environ.get(ENV_CONFIG, "").strip()),
    }


__all__ = [
    "ALLOWED_KEYS",
    "CONFIG_FILENAME",
    "ConfigError",
    "ENV_CONFIG",
    "PluginConfig",
    "config_path",
    "default_config_path",
    "describe_config",
    "load_config",
    "user_config_dir",
]
