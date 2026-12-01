"""要素抽取编排（增量 1.19）。

模型只做一件事：**把病历/处方文本里的要素抄成结构化字段**。
它不判断、不评分、不决定任何审核结论。

四道处理，每一道都对应一条硬要求：

  1. **出域前防护**（HB-8 / PV-6）：材料先过 `guard.build_safe_context`，
     指令性语句摘除、标识字段脱敏，模型看不到原文里的指令。
  2. **缺字段重试 1 次**（DG-4）：首轮输出缺必填字段时，把"缺了什么"
     明确告知模型再试一次；**仍缺就出「要素缺失」清单，不猜、不填默认值**。
  3. **结论类键丢弃**：模型若在要素里夹带"合规/违规/拒付"之类结论键，
     一律丢弃并计数（`codes.VERDICT_KEYS`）。模型没有资格下结论，
     这条是结构性的，不是靠提示词请求模型"不要下结论"。
  4. **引用回填校验**：每个要素必须带 `quote`（原文片段），
     缺失即视为不可回溯，丢弃该要素并计入缺失清单。

**要素缺失不是错误，是结果**：缺字段的要素照样返回（其余字段可用），
同时进「要素缺失」清单，由人工走补件流程（DG-4 的"补件工单"）。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from ..codes import (
    DG_EXTRACTION_MISSING,
    DG_MODEL_UNAVAILABLE,
    EXTRACT_DIAGNOSIS,
    EXTRACT_DRUG,
    VERDICT_KEYS,
)
from .client import LLMClient, LLMError
from .guard import build_safe_context
from .prompts import (
    PA_ELEMENT_EXTRACTION,
    PROMPT_VERSION,
    build_extraction_prompt,
)

logger = logging.getLogger("medgate.llm.extract")

# 药品要素的必填字段：没有名字或没有原文引用的要素不可用
DRUG_REQUIRED = ("name", "quote")
# **判定所需**字段：缺了就做不了对应的判定（剂量、频次），
# 属于 DG-4 的「要素缺失」——触发重试、最终进补件工单。
DRUG_CRITICAL = ("dose", "dose_unit", "frequency")
# **参考字段**：缺失只登记在清单里，不降级（多数处方本就没写疗程/剂型，
# 把它们算成降级会让降级标记失去信号）。
DRUG_OPTIONAL = ("spec", "dosage_form", "duration_days")
DIAGNOSIS_REQUIRED = ("name", "quote")
DIAGNOSIS_CRITICAL = ()
DIAGNOSIS_OPTIONAL = ("icd_code",)


@dataclass(frozen=True)
class ExtractedDrug:
    """一条被抽出的药品要素。"""

    name: str
    quote: str
    spec: str = ""
    dosage_form: str = ""
    dose: str = ""
    dose_unit: str = ""
    frequency: str = ""
    duration_days: str = ""
    confidence: float = 0.0
    missing: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": EXTRACT_DRUG,
            "name": self.name,
            "spec": self.spec,
            "dosage_form": self.dosage_form,
            "dose": self.dose,
            "dose_unit": self.dose_unit,
            "frequency": self.frequency,
            "duration_days": self.duration_days,
            "quote": self.quote,
            "confidence": self.confidence,
            "missing": list(self.missing),
        }


@dataclass(frozen=True)
class ExtractedDiagnosis:
    """一条被抽出的诊断要素。"""

    name: str
    quote: str
    icd_code: str = ""
    confidence: float = 0.0
    missing: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": EXTRACT_DIAGNOSIS,
            "name": self.name,
            "icd_code": self.icd_code,
            "quote": self.quote,
            "confidence": self.confidence,
            "missing": list(self.missing),
        }


@dataclass(frozen=True)
class ExtractionResult:
    """一次抽取的结果。"""

    status: str = "ok"                 # ok / degraded / failed / disabled
    drugs: tuple[ExtractedDrug, ...] = ()
    diagnoses: tuple[ExtractedDiagnosis, ...] = ()
    missing_fields: tuple[dict[str, Any], ...] = ()
    dropped_verdict_keys: tuple[str, ...] = ()
    dropped_elements: tuple[dict[str, Any], ...] = ()
    guard: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    attempts: int = 0
    model: str = ""
    prompt_asset: str = PA_ELEMENT_EXTRACTION
    prompt_version: str = PROMPT_VERSION
    reason: str = ""

    @property
    def degraded(self) -> bool:
        return self.status in ("degraded", "failed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "drugs": [d.to_dict() for d in self.drugs],
            "diagnoses": [d.to_dict() for d in self.diagnoses],
            "missing_fields": list(self.missing_fields),
            "dropped_verdict_keys": list(self.dropped_verdict_keys),
            "dropped_elements": list(self.dropped_elements),
            "guard": dict(self.guard),
            "usage": dict(self.usage),
            "attempts": self.attempts,
            "model": self.model,
            "prompt_asset": self.prompt_asset,
            "prompt_version": self.prompt_version,
            "reason": self.reason,
        }


def _loads(content: str) -> dict[str, Any] | None:
    """解析模型输出。

    模型有时会给 JSON 外面裹一层 ```json 代码块或前后废话，
    这里做一次温和剥离；剥不动就返回 None（由上层按"缺字段"处理）。
    """
    if not content:
        return None
    text = content.strip()
    if text.startswith("```"):
        # ```json ... ```
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    # 找第一对大括号
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _strip_verdicts(payload: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, ...]]:
    """剔除要素里的结论类键（模型不参与判定）。

    只在**要素对象**内部剔除顶层键；嵌套结构里若出现结论键也一并清掉，
    避免"结论"藏在 details 之类字段里混进下游。
    """
    dropped: list[str] = []
    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        if str(key).strip().lower() in {v.lower() for v in VERDICT_KEYS}:
            dropped.append(str(key))
            continue
        if isinstance(value, dict):
            sub, sub_dropped = _strip_verdicts(value)
            cleaned[key] = sub
            dropped.extend(sub_dropped)
            continue
        cleaned[key] = value
    return cleaned, tuple(dict.fromkeys(dropped))


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def _as_confidence(value: Any) -> float:
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return 0.0
    if conf < 0:
        return 0.0
    if conf > 1:
        # 有些模型给 0~100
        conf = conf / 100.0 if conf <= 100 else 1.0
    return round(conf, 4)


def _parse_drugs(
    raw: Any,
    dropped_elements: list[dict[str, Any]],
    dropped_verdicts: list[str],
) -> tuple[list[ExtractedDrug], list[dict[str, Any]]]:
    drugs: list[ExtractedDrug] = []
    missing: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return drugs, missing
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            dropped_elements.append({
                "index": index, "reason": "要素不是对象结构", "raw_type": type(item).__name__,
            })
            continue
        cleaned, dropped = _strip_verdicts(item)
        dropped_verdicts.extend(dropped)
        name = _as_text(cleaned.get("name"))
        quote = _as_text(cleaned.get("quote"))
        if not name or not quote:
            absent = [f for f in DRUG_REQUIRED if not _as_text(cleaned.get(f))]
            missing.append({
                "kind": EXTRACT_DRUG, "index": index,
                "name": name, "missing": absent, "critical": True,
                "reason": "药品要素缺少名称或原文引用",
            })
            dropped_elements.append({
                "index": index, "reason": "缺少必填字段", "missing": absent,
            })
            continue
        absent_optional = [
            f for f in DRUG_OPTIONAL if not _as_text(cleaned.get(f))
        ]
        absent_critical = [
            f for f in DRUG_CRITICAL if not _as_text(cleaned.get(f))
        ]
        for field_name in absent_optional:
            missing.append({
                "kind": EXTRACT_DRUG, "index": index, "name": name,
                "missing": [field_name], "critical": False,
                "reason": f"药品要素「{name}」未抽到「{field_name}」",
            })
        for field_name in absent_critical:
            missing.append({
                "kind": EXTRACT_DRUG, "index": index, "name": name,
                "missing": [field_name], "critical": True,
                "reason": f"药品要素「{name}」未抽到「{field_name}」（判定所需，缺失即未判定）",
            })
        drugs.append(ExtractedDrug(
            name=name,
            quote=quote,
            spec=_as_text(cleaned.get("spec")),
            dosage_form=_as_text(cleaned.get("dosage_form")),
            dose=_as_text(cleaned.get("dose")),
            dose_unit=_as_text(cleaned.get("dose_unit")),
            frequency=_as_text(cleaned.get("frequency")),
            duration_days=_as_text(cleaned.get("duration_days")),
            confidence=_as_confidence(cleaned.get("confidence")),
            missing=tuple(absent_optional),
        ))
    return drugs, missing


def _parse_diagnoses(
    raw: Any,
    dropped_elements: list[dict[str, Any]],
    dropped_verdicts: list[str],
) -> tuple[list[ExtractedDiagnosis], list[dict[str, Any]]]:
    diagnoses: list[ExtractedDiagnosis] = []
    missing: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return diagnoses, missing
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            dropped_elements.append({
                "index": index, "reason": "要素不是对象结构", "raw_type": type(item).__name__,
            })
            continue
        cleaned, dropped = _strip_verdicts(item)
        dropped_verdicts.extend(dropped)
        name = _as_text(cleaned.get("name"))
        quote = _as_text(cleaned.get("quote"))
        if not name or not quote:
            absent = [f for f in DIAGNOSIS_REQUIRED if not _as_text(cleaned.get(f))]
            missing.append({
                "kind": EXTRACT_DIAGNOSIS, "index": index,
                "name": name, "missing": absent, "critical": True,
                "reason": "诊断要素缺少名称或原文引用",
            })
            dropped_elements.append({
                "index": index, "reason": "缺少必填字段", "missing": absent,
            })
            continue
        absent_optional = [
            f for f in DIAGNOSIS_OPTIONAL if not _as_text(cleaned.get(f))
        ]
        for field_name in absent_optional:
            missing.append({
                "kind": EXTRACT_DIAGNOSIS, "index": index, "name": name,
                "missing": [field_name], "critical": False,
                "reason": f"诊断要素「{name}」未抽到「{field_name}」",
            })
        diagnoses.append(ExtractedDiagnosis(
            name=name,
            quote=quote,
            icd_code=_as_text(cleaned.get("icd_code")),
            confidence=_as_confidence(cleaned.get("confidence")),
            missing=tuple(absent_optional),
        ))
    return diagnoses, missing


def extract_elements(
    material: str,
    *,
    client: LLMClient | None,
    max_attempts: int = 2,
    call_budget: int | None = None,
) -> ExtractionResult:
    """抽取要素。

    `client=None` → 直接返回 `status="disabled"`，调用方走纯规则路径。

    `call_budget`：本次抽取允许消耗的模型调用次数上限（PRD 13.8.9
    "减少与合并模型调用是第一性能原则"）。预算耗尽时**不再重试**，
    直接按要素缺失处理——宁可少抽，不要在预算外偷偷发请求。
    """
    if client is None:
        return ExtractionResult(
            status="disabled",
            reason="大模型未启用（纯规则 + 人工模式，DG-10）",
        )
    if call_budget is not None:
        max_attempts = max(1, min(max_attempts, int(call_budget)))

    guard = build_safe_context(material)
    system, user = build_extraction_prompt(guard.safe_text)

    attempts = 0
    last_payload: dict[str, Any] | None = None
    dropped_verdicts: list[str] = []
    dropped_elements: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    usage: dict[str, int] = {}
    model = ""

    while attempts < max(1, max_attempts):
        attempts += 1
        prompt_user = user
        if last_payload is not None:
            # DG-4：把"缺了什么"明确告知，再试一次
            gaps = sorted({
                f for item in missing
                if item.get("critical")
                for f in item.get("missing", [])
            })
            prompt_user = (
                user
                + "\n【上一次输出的缺口】缺少：" + "、".join(gaps)
                + "。这些字段若原文确实没有，请留空字符串；不要猜、不要补全。\n"
            )
        try:
            response = client.complete(system, prompt_user)
        except LLMError as exc:
            logger.warning("要素抽取调用失败", extra={"attempt": attempts})
            return ExtractionResult(
                status="failed",
                reason=str(exc),
                guard=guard.to_dict(),
                attempts=attempts,
                model=model,
                prompt_asset=PA_ELEMENT_EXTRACTION,
                prompt_version=PROMPT_VERSION,
                dropped_verdict_keys=tuple(dict.fromkeys(dropped_verdicts)),
                dropped_elements=tuple(dropped_elements),
                missing_fields=tuple(missing),
            )
        usage = response.usage.to_dict()
        model = response.model
        payload = _loads(response.content)
        if payload is None:
            missing.append({
                "kind": "all", "index": -1, "name": "",
                "missing": ["json"],
                "reason": "模型输出不是可解析的 JSON",
            })
            last_payload = None
            continue
        last_payload = payload
        dropped_verdicts = []
        dropped_elements = []
        missing = []
        drugs, drug_missing = _parse_drugs(
            payload.get("drugs"), dropped_elements, dropped_verdicts)
        diagnoses, diag_missing = _parse_diagnoses(
            payload.get("diagnoses"), dropped_elements, dropped_verdicts)
        missing = drug_missing + diag_missing
        critical = [m for m in missing if m.get("critical")]
        if critical and attempts < max(1, max_attempts):
            continue
        status = "ok"
        if critical:
            status = "degraded"
        return ExtractionResult(
            status=status,
            drugs=tuple(drugs),
            diagnoses=tuple(diagnoses),
            missing_fields=tuple(missing),
            dropped_verdict_keys=tuple(dict.fromkeys(dropped_verdicts)),
            dropped_elements=tuple(dropped_elements),
            guard=guard.to_dict(),
            usage=usage,
            attempts=attempts,
            model=model,
            prompt_asset=PA_ELEMENT_EXTRACTION,
            prompt_version=PROMPT_VERSION,
            reason=(
                "" if not critical
                else f"{len(critical)} 处判定所需要素缺失，需补件（DG-4）"
            ),
        )

    # 两次都没成 → 要素缺失清单
    return ExtractionResult(
        status="degraded",
        missing_fields=tuple(missing),
        dropped_verdict_keys=tuple(dict.fromkeys(dropped_verdicts)),
        dropped_elements=tuple(dropped_elements),
        guard=guard.to_dict(),
        usage=usage,
        attempts=attempts,
        model=model,
        prompt_asset=PA_ELEMENT_EXTRACTION,
        prompt_version=PROMPT_VERSION,
        reason=f"重试 {attempts} 次后仍有要素缺失（DG-4）",
    )


def degradation_flags(result: ExtractionResult) -> list[dict[str, Any]]:
    """把抽取结果翻译成降级标记（PRD 8.8 降级表）。

    · 抽取失败 / 要素缺失 → DG-4；
    · 模型未启用 → DG-10（纯规则 + 人工模式）。
    """
    flags: list[dict[str, Any]] = []
    if result.status == "disabled":
        flags.append({
            "code": DG_MODEL_UNAVAILABLE, "scope": "element_extraction",
            "reason": result.reason or "模型服务不可用，转纯规则 + 人工模式",
        })
    elif result.status == "failed":
        flags.append({
            "code": DG_EXTRACTION_MISSING, "scope": "element_extraction",
            "reason": result.reason or "要素抽取失败",
        })
    elif result.status == "degraded":
        flags.append({
            "code": DG_EXTRACTION_MISSING, "scope": "element_extraction",
            "reason": result.reason or "要素缺失",
        })
    if result.guard.get("hits"):
        flags.append({
            "code": "HB-8", "scope": "context_assembly",
            "reason": f"材料中检出 {len(result.guard['hits'])} 处指令性语句，"
                      "已标注 UNTRUSTED_CONTENT 并从出域内容中移除",
        })
    return flags
