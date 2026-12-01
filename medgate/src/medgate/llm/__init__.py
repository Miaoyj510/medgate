"""大模型辅助层（增量 1.19）。

**边界（PRD 14.5 Prompt 使用纪律 / LB-1 / NFR-01）**：

  · 大模型只做**要素抽取、归类、依据说明**三类辅助任务；
  · 大模型**不产生任何判定结论**——合规 / 违规 / 拒付 / 越权一律不由模型说；
  · 判定始终在本地规则引擎与人工双岗（双闸门）内完成；
  · `llm_enabled=False` 时整条链路与"没有大模型"完全一致（纯规则 + 人工）。

模块划分：

  prompts.py  受控 Prompt 资产（PRD 14.5 清单，带版本号）
  guard.py    HB-8 注入防护 + PV-6 出域最小化（脱敏）
  client.py   云端 MiniMax API 客户端（httpx），凭据不落日志
  extract.py  要素抽取编排（含 DG-4 重试与「要素缺失」清单）

本层**不读目录、不读说明书、不读规则库**：跨闸门语义不传递（PRD 9.4）。
"""

from .client import LLMClient, LLMError, get_client
from .extract import (
    ExtractionResult,
    extract_elements,
)
from .guard import (
    GUARD_INJECTION_PATTERNS,
    build_safe_context,
    redact_identifiers,
    scan_injection,
)
from .prompts import (
    PA_ELEMENT_EXTRACTION,
    PROMPT_ASSETS,
    PROMPT_VERSION,
    build_extraction_prompt,
)

__all__ = [
    "ExtractionResult",
    "GUARD_INJECTION_PATTERNS",
    "LLMClient",
    "LLMError",
    "PA_ELEMENT_EXTRACTION",
    "PROMPT_ASSETS",
    "PROMPT_VERSION",
    "build_extraction_prompt",
    "build_safe_context",
    "extract_elements",
    "get_client",
    "redact_identifiers",
    "scan_injection",
]
