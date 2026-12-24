"""OpenAI 兼容 Chat Completions 客户端，内置 Agent 可在插话时取消网络请求。

只要求服务实现 ``POST {base_url}/chat/completions`` 与 function calling：
OpenAI、DeepSeek、通义千问 DashScope 兼容模式、Moonshot/Kimi、OpenRouter、
SiliconFlow、Gemini 的 OpenAI 兼容端点、Ollama、vLLM、LM Studio 等都走同一套
协议。这是独立命令行循环使用的客户端；在宿主 agent 中运行时，规划与推理
使用宿主自己的模型，不读取插件配置。以下配置只用于可选的命令行循环，
全部来自环境变量（``from_env`` 也可显式传参，方便测试）：

* ``SAY_PILOT_LLM_BASE_URL`` —— 默认 ``https://api.openai.com/v1``
* ``SAY_PILOT_LLM_API_KEY``  —— 可选；本地模型（Ollama 等）不填
* ``SAY_PILOT_LLM_MODEL``    —— 默认 ``gpt-4o-mini``
* ``SAY_PILOT_LLM_VISION``   —— 默认开启；设为 0 才关闭窗口图片
* ``SAY_PILOT_LLM_TIMEOUT_S``—— 默认 120 秒

没有 key 时使用 ``OPENAI_API_KEY`` 作为回退（标准的 API Key 用法，不是账号登录）。
密钥只用于请求头，任何返回值 / 错误信息里都不包含它。
"""

from __future__ import annotations

import io
import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import wait
from dataclasses import dataclass
from typing import Any

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


class LLMError(RuntimeError):
    """模型接口调用失败；``hint`` 给用户可执行的下一步（不含任何密钥）。"""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": "LLM_ERROR", "message": str(self)}
        if self.hint:
            out["hint"] = self.hint
        return out


@dataclass
class LLMConfig:
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    model: str = DEFAULT_MODEL
    timeout_s: float = 120.0
    vision: bool = True

    @classmethod
    def from_env(
        cls,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout_s: float | None = None,
        vision: bool | None = None,
    ) -> "LLMConfig":
        env = os.environ
        resolved_base = (base_url or env.get("SAY_PILOT_LLM_BASE_URL") or DEFAULT_BASE_URL).strip()
        resolved_key = api_key
        if resolved_key is None:
            resolved_key = env.get("SAY_PILOT_LLM_API_KEY") or env.get("OPENAI_API_KEY") or ""
        resolved_model = (model or env.get("SAY_PILOT_LLM_MODEL") or DEFAULT_MODEL).strip()
        resolved_timeout = timeout_s
        if resolved_timeout is None:
            raw = env.get("SAY_PILOT_LLM_TIMEOUT_S", "").strip()
            try:
                resolved_timeout = float(raw) if raw else 120.0
            except ValueError:
                resolved_timeout = 120.0
        resolved_vision = vision
        if resolved_vision is None:
            resolved_vision = env.get("SAY_PILOT_LLM_VISION", "").strip() != "0"
        return cls(
            base_url=resolved_base.rstrip("/") or DEFAULT_BASE_URL,
            api_key=resolved_key.strip(),
            model=resolved_model or DEFAULT_MODEL,
            timeout_s=resolved_timeout,
            vision=resolved_vision,
        )

    def is_local(self) -> bool:
        try:
            host = urllib.parse.urlsplit(self.base_url).hostname or ""
        except ValueError:
            return False
        return host.lower() in _LOCAL_HOSTS

    def configured(self) -> bool:
        """能不能直接发请求：本地模型不需要 key，其余需要 key。"""
        return bool(self.base_url and self.model and (self.api_key or self.is_local()))

    def public_dict(self) -> dict[str, object]:
        """可安全打印的配置：只说明有没有 key，不输出 key 本身。"""
        return {
            "base_url": self.base_url,
            "model": self.model,
            "vision": self.vision,
            "api_key_set": bool(self.api_key),
            "local": self.is_local(),
            "configured": self.configured(),
        }


def _content_text(value: object) -> str:
    """把 ``content`` 规整成字符串：兼容纯字符串与 content parts 数组两种形态。"""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _http_hint(status: int) -> str:
    if status in (401, 403):
        return (
            "检查 SAY_PILOT_LLM_API_KEY 是否有效（这里用的是 API Key，"
            "不需要 ChatGPT 账号登录），以及该 Key 是否有权访问这个模型"
        )
    if status == 404:
        return (
            "检查 SAY_PILOT_LLM_BASE_URL 是否写对（多数服务需要带 /v1 后缀）"
            "以及 SAY_PILOT_LLM_MODEL 是否存在"
        )
    if status == 429:
        return "触发限流或额度用尽：稍后重试，或换一个服务商 / 模型"
    if status == 400:
        return (
            "请求被拒绝：常见原因是模型名写错、该模型不支持 tools（function calling），"
            "或 BASE_URL 不是 OpenAI 兼容的 /chat/completions 端点"
        )
    return "检查服务商状态与 SAY_PILOT_LLM_* 配置"


async def _post_async(request: urllib.request.Request, timeout: float) -> bytes:
    # 复用 MCP 已安装的异步 HTTP 客户端，兼容使用原包名的早期版本。
    try:
        import httpx2 as http
    except ModuleNotFoundError:
        import httpx as http

    try:
        async with http.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            async with client.stream(
                "POST", request.full_url, content=request.data, headers=dict(request.header_items()),
            ) as response:
                if response.is_success:
                    return await response.aread()
                detail = bytearray()
                async for chunk in response.aiter_bytes():
                    detail.extend(chunk[:300 - len(detail)])
                    if len(detail) >= 300:
                        break
                raise urllib.error.HTTPError(
                    request.full_url, response.status_code, response.reason_phrase,
                    response.headers, io.BytesIO(detail),
                )
    except (http.HTTPError, http.InvalidURL) as exc:
        raise urllib.error.URLError(type(exc).__name__) from exc


def _post_interruptible(
    request: urllib.request.Request, timeout: float, cancelled: Callable[[], bool],
) -> bytes:
    from anyio.from_thread import start_blocking_portal

    # 在原任务上下文检查版本。退出时等待异步请求和连接回收，不遗留后台读取。
    with start_blocking_portal() as portal:
        if cancelled():
            raise LLMError("模型请求已取消")
        future = portal.start_task_soon(_post_async, request, timeout)
        while not wait([future], timeout=0.03).done:
            if cancelled():
                future.cancel()
                raise LLMError("模型请求已取消")
        return future.result()


class OpenAICompatibleClient:
    """最小 Chat Completions 客户端（非流式，支持 tools）。"""

    def __init__(self, config: LLMConfig | None = None) -> None:
        self.config = config or LLMConfig.from_env()

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        temperature: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """发一轮 chat 请求，返回 ``choices[0].message``（含 content / tool_calls）。"""
        cfg = self.config
        url = cfg.base_url.rstrip("/") + "/chat/completions"
        body: dict[str, Any] = {"model": cfg.model, "messages": messages}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        if temperature is not None:
            body["temperature"] = temperature
        request = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        if cfg.api_key:
            request.add_header("Authorization", f"Bearer {cfg.api_key}")
        try:
            if cancelled is not None:
                raw = _post_interruptible(request, cfg.timeout_s, cancelled)
            else:
                with urllib.request.urlopen(request, timeout=cfg.timeout_s) as resp:
                    raw = resp.read()
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read(300).decode("utf-8", "replace").strip()
            except Exception:  # noqa: BLE001 - 读错误正文失败不应盖住状态码
                pass
            # 一些兼容服务会在报错正文回显原始请求，含图的请求不转发错误正文。
            if any(isinstance(item.get("content"), list) for item in messages):
                detail = ""
            raise LLMError(
                f"模型接口返回 HTTP {e.code}" + (f": {detail}" if detail else ""),
                _http_hint(e.code),
            ) from e
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            raise LLMError(
                f"连不上模型接口 {cfg.base_url}：{e}",
                "检查 SAY_PILOT_LLM_BASE_URL 与网络连通性；"
                "本地模型可用 http://127.0.0.1:11434/v1（Ollama）之类地址",
            ) from e
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise LLMError(
                "模型接口返回的不是 JSON",
                "确认 SAY_PILOT_LLM_BASE_URL 指向 OpenAI 兼容服务且没有多余路径",
            ) from e
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            message = data.get("error") if isinstance(data, dict) else None
            detail = ""
            if isinstance(message, dict) and message.get("message"):
                detail = f"：{message['message']}"
            elif isinstance(message, str):
                detail = f"：{message}"
            if any(isinstance(item.get("content"), list) for item in messages):
                detail = ""
            raise LLMError(
                "模型接口响应缺少 choices" + detail,
                "确认服务实现的是 OpenAI 兼容的 /chat/completions",
            )
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        if not isinstance(message, dict):
            raise LLMError("模型接口响应缺少 message 字段")
        tool_calls = message.get("tool_calls")
        result = {
            "role": "assistant",
            "content": _content_text(message.get("content")),
            "tool_calls": tool_calls if isinstance(tool_calls, list) else [],
        }
        usage = data.get("usage")
        if isinstance(usage, dict):
            counts = {key: usage[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                      if type(usage.get(key)) is int and usage[key] >= 0}
            if counts:
                result["usage"] = counts
        return result


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "LLMConfig",
    "LLMError",
    "OpenAICompatibleClient",
]
