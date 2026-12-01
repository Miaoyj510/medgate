"""云端大模型客户端（增量 1.19）。

形态：**云 API + API Key**（本机 i5-1135G7 4C/8T / 16GB / 无独立 GPU，
不具备承载任何本地模型权重的能力，PRD 13.8.9 强制项 DEP-11）。
协议走 MiniMax 的 OpenAI 兼容接口（`{base}/chat/completions`）。

三条纪律：

  1. **凭据不外泄**：API Key 用 `SecretStr` 持有；异常信息里只带异常类型，
     绝不回显请求头、请求体或 Key 本身（评审 S1/S2 的同款要求）。
  2. **不发患者材料**：本客户端**只负责把已经过 `guard.build_safe_context`
     的文本发出去**。调用方若绕过 guard 直接把原文丢进来，本客户端
     不做二次判断——但抽取层是唯一入口，且入口处强制走 guard。
  3. **有预算**：单件业务的模型调用次数受 `llm_call_budget_per_case` 限制，
     并发受 `max_llm_concurrency` 限制（PRD 13.8.9 的调用次数原则：
     减少与合并模型调用是第一性能原则）。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Protocol

from ..config import Settings, get_settings

logger = logging.getLogger("medgate.llm")


class LLMError(RuntimeError):
    """模型调用失败（超时 / HTTP 错误 / 响应不可解析）。

    异常消息**只带类型与状态码**，不带请求体、请求头或 Key。
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class LLMUsage:
    """一次调用的用量（用于成本与预算观测）。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass(frozen=True)
class LLMResponse:
    """一次调用的结果。"""

    content: str
    model: str
    usage: LLMUsage = LLMUsage()
    raw: dict[str, Any] | None = None


class LLMClient(Protocol):
    """抽取层依赖的最小接口（测试用假实现替掉即可）。"""

    def complete(self, system: str, user: str, *, max_tokens: int = 2048,
                 temperature: float = 0.0) -> LLMResponse:
        ...


class MiniMaxClient:
    """MiniMax 云 API 客户端（OpenAI 兼容协议）。"""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        key = self._settings.minimax_api_key.get_secret_value()
        if not key:
            raise LLMError("未配置 MiniMax API Key（MINIMAX_API_KEY 为空）")
        self._key = key
        self._semaphore = threading.BoundedSemaphore(
            max(1, int(self._settings.max_llm_concurrency))
        )
        self._call_count = 0
        self._lock = threading.Lock()

    # ---- 观测 ----
    @property
    def call_count(self) -> int:
        with self._lock:
            return self._call_count

    def _count_call(self) -> None:
        with self._lock:
            self._call_count += 1

    def complete(
        self,
        system: str,
        user: str,
        *,
        max_tokens: int = 2048,
        temperature: float = 0.0,
    ) -> LLMResponse:
        """调用一次 chat completions。失败一律抛 `LLMError`。"""
        import httpx

        base = self._settings.minimax_base_url.rstrip("/")
        url = f"{base}/chat/completions"
        payload = {
            "model": self._settings.minimax_model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
        }
        attempts = max(1, int(self._settings.minimax_max_retries) + 1)
        last_error: Exception | None = None
        with self._semaphore:
            for attempt in range(attempts):
                try:
                    with httpx.Client(timeout=self._settings.minimax_timeout) as client:
                        response = client.post(url, json=payload, headers=headers)
                    if response.status_code >= 400:
                        last_error = LLMError(
                            f"模型接口返回 HTTP {response.status_code}",
                            status_code=response.status_code,
                        )
                        # 4xx（除 429）重试没有意义
                        if response.status_code < 500 and response.status_code != 429:
                            raise last_error
                    else:
                        self._count_call()
                        return self._parse(response.json())
                except LLMError:
                    raise
                except httpx.TimeoutException as exc:
                    last_error = LLMError(f"模型接口超时（{type(exc).__name__}）")
                except httpx.HTTPError as exc:
                    last_error = LLMError(f"模型接口网络错误（{type(exc).__name__}）")
                except Exception as exc:  # noqa: BLE001
                    last_error = LLMError(f"模型调用失败（{type(exc).__name__}）")
                if attempt < attempts - 1:
                    logger.warning("模型调用失败，准备重试", extra={"attempt": attempt + 1})
        raise last_error or LLMError("模型调用失败")

    def _parse(self, data: dict[str, Any]) -> LLMResponse:
        try:
            choices = data.get("choices") or []
            content = str(choices[0]["message"]["content"] or "")
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"模型响应结构不可解析（{type(exc).__name__}）") from exc
        usage_raw = data.get("usage") or {}
        usage = LLMUsage(
            prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
            completion_tokens=int(usage_raw.get("completion_tokens") or 0),
            total_tokens=int(usage_raw.get("total_tokens") or 0),
        )
        return LLMResponse(
            content=content,
            model=str(data.get("model") or self._settings.minimax_model),
            usage=usage,
            raw=data,
        )


def get_client(settings: Settings | None = None) -> LLMClient | None:
    """按配置取客户端。

    **未启用时返回 None**（而不是返回一个假客户端）：调用方据此走
    "纯规则 + 人工"路径（DG-10），链路与没有大模型时完全一致。
    """
    settings = settings or get_settings()
    if not settings.llm_enabled:
        return None
    return MiniMaxClient(settings)
