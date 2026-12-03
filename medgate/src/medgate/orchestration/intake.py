"""受理与要素抽取（增量 1.19，PRD 10.1 主流程第 2 步）。

编排流程的第 2 步是"要素抽取与规范化"，本模块是它的落点：

    原始材料（病程 / 处方文本） ──► 抽取层 ──► 结构化要素 ──► 两道闸门

三条纪律：

  1. **模型抽的是输入，不是结论**。抽出来的药品/诊断要素进入闸门后，
     目录比对、说明书比对、限价核对仍全部由确定性规则执行。
  2. **HIS 已有的结构化数据优先**。若案件里已经有 `prescriptions` /
     `diagnoses`，抽取结果**不覆盖**它们，只补齐缺失的部分——
     院内系统已结构化的字段比模型抽出来的更可信。
  3. **模型不可用时链路不变**。`llm_enabled=False` 或没有原始材料时，
     本模块不做任何事，案件照原样进闸门（DG-10）。

「要素缺失」清单会同时进入三处：抽取留痕、案件治理待办、
以及受理页的要素缺失提示（对应 DG-4 的"补件工单"）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from ..codes import GOV_INFO_MISSING
from ..llm.client import LLMClient, get_client
from ..llm.extract import ExtractionResult, degradation_flags, extract_elements
from ..models import ElementExtraction


@dataclass(frozen=True)
class IntakeResult:
    """受理阶段的抽取结果。"""

    prescriptions: tuple[dict[str, Any], ...] = ()
    diagnoses: tuple[dict[str, Any], ...] = ()
    extraction: dict[str, Any] = field(default_factory=dict)
    missing_elements: tuple[dict[str, Any], ...] = ()
    governance: tuple[dict[str, Any], ...] = ()
    degradation_flags: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "prescriptions": list(self.prescriptions),
            "diagnoses": list(self.diagnoses),
            "extraction": dict(self.extraction),
            "missing_elements": list(self.missing_elements),
            "governance": list(self.governance),
            "degradation_flags": list(self.degradation_flags),
        }


def _drug_to_prescription(drug: dict[str, Any], index: int) -> dict[str, Any]:
    """抽出的药品要素 → 闸门认识的处方结构。

    只填**抽到的**字段；抽不到的留空（不填默认值）。
    空字段会让下游判"未判定"，这正是我们要的：**缺就是缺，不猜**。
    """
    payload: dict[str, Any] = {
        "rx_ref": f"RX{index}",
        "name": drug.get("name") or "",
        "quote": drug.get("quote") or "",
        "source": "llm_extraction",
    }
    for key in ("spec", "dosage_form", "dose", "dose_unit", "frequency", "duration_days"):
        value = drug.get(key)
        if value:
            payload[key] = value
    return payload


def _diagnosis_to_dict(diagnosis: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": diagnosis.get("name") or "",
        "quote": diagnosis.get("quote") or "",
        "source": "llm_extraction",
    }
    if diagnosis.get("icd_code"):
        payload["icd_code"] = diagnosis["icd_code"]
    return payload


def _merge(
    existing: list[dict[str, Any]],
    extracted: list[dict[str, Any]],
    key: str,
    unmergeable: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """已有结构化数据优先，抽取结果只补空缺。

    **同名多行时不得按第一条合并**（R10-S12）：HIS 里有
    「阿莫西林胶囊 0.25g」「阿莫西林胶囊 0.5g」两行时，
    模型抽到的剂量会挂到**第一行**上，另一行仍空 —— 挂错行比不挂更危险。
    现在合并键带上规格与剂量单位；仍然无法唯一定位时**不合并**，
    并把"没合并上"记进 `unmergeable`（R11-S-21'）——
    静默丢弃等于"把已抽到的证据扔掉，再要求补件"。
    """
    merged = [dict(item) for item in existing]
    if unmergeable is None:
        unmergeable = []
    for item in extracted:
        name = str(item.get(key) or "").strip()
        if not name:
            continue
        candidates = [
            m for m in merged if str(m.get(key) or "").strip() == name
        ]
        if len(candidates) > 1:
            # 同名多行：规格 + 剂量单位都一致才算同一行
            narrowed = [
                m for m in candidates
                if str(m.get("spec") or "").strip() == str(item.get("spec") or "").strip()
                and str(m.get("dose_unit") or "").strip()
                == str(item.get("dose_unit") or "").strip()
            ]
            if len(narrowed) != 1:
                # 无法唯一定位 → 不合并（不猜），但**必须留痕**（R11-S-21'）：
                # 静默丢弃等于"把已抽到的证据扔掉，再要求补件"。
                unmergeable.append({
                    "key": key,
                    "name": name,
                    "candidates": [str(m.get(key) or "") for m in candidates],
                    "reason": "同名多条目且规格/剂量单位无法唯一定位，抽取结果未合并",
                })
                continue
            candidates = narrowed
        hit = candidates[0] if candidates else None
        if hit is None:
            merged.append(item)
            continue
        for field_name, value in item.items():
            if field_name in ("rx_ref", "source"):
                continue
            if not hit.get(field_name) and value:
                hit[field_name] = value
    return merged


def persist_extraction(
    session: Session,
    case_id: str | None,
    result: ExtractionResult,
) -> ElementExtraction:
    """把一次抽取固化下来（案件回放要用，FR-GATE-04）。"""
    row = ElementExtraction(
        case_id=case_id,
        status=result.status,
        prompt_asset=result.prompt_asset,
        prompt_version=result.prompt_version,
        model=result.model or None,
        attempts=result.attempts,
        elements_json=json.dumps(
            {"drugs": [d.to_dict() for d in result.drugs],
             "diagnoses": [d.to_dict() for d in result.diagnoses]},
            ensure_ascii=False,
        ),
        missing_json=json.dumps(list(result.missing_fields), ensure_ascii=False),
        guard_json=json.dumps(result.guard, ensure_ascii=False),
        usage_json=json.dumps(result.usage, ensure_ascii=False),
        created_at=datetime.now(),
    )
    session.add(row)
    session.flush()
    return row


def run_intake(
    case: dict[str, Any],
    *,
    session: Session | None = None,
    client: LLMClient | None = None,
    case_id: str | None = None,
) -> IntakeResult:
    """受理与要素抽取。

    没有原始材料 → 原样返回（不做任何抽取）。
    模型未启用 → 原样返回，`extraction.status = "disabled"`。
    """
    material = str(case.get("raw_material") or "").strip()
    if not material:
        return IntakeResult(
            prescriptions=tuple(case.get("prescriptions") or []),
            diagnoses=tuple(case.get("diagnoses") or []),
            extraction={"status": "skipped", "reason": "案件未提供原始材料文本"},
        )

    if client is None:
        client = get_client()

    # 单件模型调用预算（PRD 13.8.9）：预算耗尽即停止重试，
    # 剩余要素按缺失处理并转补件，不在预算外偷偷发请求。
    from ..config import get_settings

    budget = get_settings().llm_call_budget_per_case
    result = extract_elements(material, client=client, call_budget=budget)

    if session is not None:
        persist_extraction(session, case_id or str(case.get("case_id") or "") or None, result)

    extracted_drugs = [d.to_dict() for d in result.drugs]
    extracted_diagnoses = [d.to_dict() for d in result.diagnoses]
    unmergeable: list[dict[str, Any]] = []
    prescriptions = _merge(
        list(case.get("prescriptions") or []),
        [_drug_to_prescription(d, i) for i, d in enumerate(extracted_drugs, start=1)],
        "name", unmergeable,
    )
    diagnoses = _merge(
        list(case.get("diagnoses") or []),
        [_diagnosis_to_dict(d) for d in extracted_diagnoses],
        "name", unmergeable,
    )

    governance: list[dict[str, Any]] = []
    for item in unmergeable:
        # 抽到了但挂不上去 → 进治理待办，人工确认挂哪一行（R11-S-21'）
        governance.append({
            "category": GOV_INFO_MISSING,
            "subject": item.get("name") or "要素抽取",
            "reason": item.get("reason") or "抽取结果无法合并",
            "hint": "HIS 同名多条目且规格无法区分：请人工确认抽取结果归属哪一行",
            "candidates": list(item.get("candidates") or []),
        })
    for item in result.missing_fields:
        governance.append({
            "category": GOV_INFO_MISSING,
            "subject": item.get("name") or "要素抽取",
            "reason": item.get("reason") or "要素缺失",
            "hint": "退回补件：按缺失字段补齐原始记录后重新提交（DG-4）",
            "missing": list(item.get("missing") or []),
        })

    return IntakeResult(
        prescriptions=tuple(prescriptions),
        diagnoses=tuple(diagnoses),
        extraction=result.to_dict(),
        missing_elements=result.missing_fields,
        governance=tuple(governance),
        degradation_flags=tuple(degradation_flags(result)),
    )
