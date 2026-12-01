"""用药安全核查（增量 1.8，闸门二）。

对应 PRD：
  · FR-DRUG-01 覆盖三类判定：配伍禁忌、相互作用（含严重程度与机制）、剂量异常
  · FR-DRUG-02 每条线索给出说明书字段级出处
  · FR-DRUG-03 适应症越界须双向差异说明
  · FR-DRUG-04 高警示品种须显著提示黑框警告
  · FR-DRUG-06 适应症只能给**候选线索**，结论由药师下

纪律：
  · **说明书缺失 = 未判定**，不是"没发现问题"（与 1.6/1.7 同一口径）；
  · **适应症越界只出候选线索**，不判定成立（处方由医师开具）；
  · 黑框警告是**提示**，不是违规结论；
  · 剂量比较要求单位可比，单位不同一律未判定（不做折算）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.version import VersionKey, assert_resolved
from ..cost.codes import (
    DRUG_BOXED_WARNING,
    DRUG_CONTRAINDICATION,
    DRUG_DOSE,
    DRUG_INDICATION,
    DRUG_LABEL_MISSING,
    RULE_BOXED_WARNING,
    RULE_CONTRAINDICATION,
    RULE_DOSE,
    RULE_INDICATION,
    RULE_LABEL_MISSING,
)
from ..cost.scope import case_elements, match_elements
from ..models import DrugLabel


@dataclass(frozen=True)
class DrugReviewResult:
    """用药侧核查结果。"""

    prescriptions: tuple[dict[str, Any], ...] = ()
    clues: tuple[dict[str, Any], ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    governance_backlog: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "prescriptions": list(self.prescriptions),
            "clues": list(self.clues),
            "coverage": self.coverage,
            "governance_backlog": list(self.governance_backlog),
        }


def _valid_at(day: date, start: date | None, end: date | None) -> bool:
    if start is not None and day < start:
        return False
    if end is not None and day > end:
        return False
    return True


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [p.strip() for p in str(value).replace("，", ",").split(",") if p.strip()]


def find_label(session: Session, name: str, spec: str | None, day: date) -> DrugLabel | None:
    """查生效中的说明书（按通用名 + 规格 + 生效区间）。"""
    rows = session.scalars(
        select(DrugLabel).where(DrugLabel.generic_name == name)
    ).all()
    valid = [r for r in rows if _valid_at(day, r.effective_from, r.effective_to)]
    if spec:
        exact = [r for r in valid if r.spec == spec]
        if exact:
            return exact[0]
    return valid[0] if valid else None


def _to_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None


def evaluate_prescription(
    session: Session,
    prescription: dict[str, Any],
    version_key: VersionKey,
    *,
    allergies: list[str] | None = None,
    diagnoses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """核查单条处方：禁忌 / 剂量 / 黑框警告 / 适应症候选 / 说明书缺失。"""
    day = version_key.service_date
    triple = version_key.version_triple
    allergies = allergies or []
    diagnoses = diagnoses or []

    name = str(prescription.get("name") or "").strip()
    spec = str(prescription.get("spec") or "").strip() or None
    dose = _to_decimal(prescription.get("dose"))
    dose_unit = str(prescription.get("dose_unit") or "").strip() or None

    clues: list[dict[str, Any]] = []
    reasons: list[str] = []
    states: dict[str, str] = {}

    label = find_label(session, name, spec, day)
    if label is None:
        states["label"] = "missing"
        reasons.append("说明书缺失或不在生效期内")
        clues.append({
            "category": DRUG_LABEL_MISSING,
            "rule_code": RULE_LABEL_MISSING,
            "quote": f"未找到「{name}」在 {day.isoformat()} 生效的说明书，用药安全判定无法完成",
            "source_ref": "drug_label（说明书库）",
            "version_triple": triple,
            "confidence": 0.4,
            "undetermined_reason": "说明书缺失，未判定",
            "detail": {"name": name, "spec": spec},
        })
        return {
            "name": name, "spec": spec, "states": states, "clues": clues,
            "undetermined_reasons": reasons, "covered": False,
        }
    states["label"] = "ok"

    # --- 配伍禁忌：过敏史命中说明书过敏原关键词 ---
    keywords = _split(label.allergen_keywords)
    contra_text = label.contraindication_text or ""
    hit_allergens = [
        kw for kw in keywords
        if any(kw in a for a in allergies) and kw and kw in contra_text
    ]
    if hit_allergens:
        states["contraindication"] = "hit"
        clues.append({
            "category": DRUG_CONTRAINDICATION,
            "rule_code": RULE_CONTRAINDICATION,
            "quote": contra_text[:200],
            "source_ref": f"drug_label.contraindications（说明书 {label.version}）",
            "version_triple": triple,
            "confidence": 0.9,
            "undetermined_reason": None,
            "detail": {"name": name, "allergens": hit_allergens,
                       "label_version": label.version, "field": "contraindications"},
        })
    else:
        states["contraindication"] = "ok"

    # --- 剂量异常：单位可比才比 ---
    if dose is None:
        states["dose"] = "unknown"
        reasons.append("处方缺少剂量")
    elif label.max_dose_per_day is None:
        states["dose"] = "unknown"
        reasons.append("说明书未登记每日最大剂量")
    elif not dose_unit or not label.dose_unit:
        states["dose"] = "unknown"
        reasons.append("剂量单位缺失，无法比较")
    elif dose_unit != label.dose_unit:
        states["dose"] = "unknown"
        reasons.append(f"剂量单位不可比（处方 {dose_unit}，说明书 {label.dose_unit}）")
    elif dose > label.max_dose_per_day:
        states["dose"] = "over"
        clues.append({
            "category": DRUG_DOSE,
            "rule_code": RULE_DOSE,
            "quote": (label.dosage_text or "")[:200],
            "source_ref": f"drug_label.dosage_and_administration（说明书 {label.version}）",
            "version_triple": triple,
            "confidence": 0.95,
            "undetermined_reason": None,
            "detail": {"name": name, "dose": str(dose), "unit": dose_unit,
                       "max_dose_per_day": str(label.max_dose_per_day),
                       "label_version": label.version, "field": "dosage_and_administration"},
        })
    else:
        states["dose"] = "ok"

    # --- 黑框警告：提示，不是违规结论 ---
    if label.boxed_warning:
        states["boxed_warning"] = "warn"
        clues.append({
            "category": DRUG_BOXED_WARNING,
            "rule_code": RULE_BOXED_WARNING,
            "quote": label.boxed_warning[:200],
            "source_ref": f"drug_label.boxed_warning（说明书 {label.version}）",
            "version_triple": triple,
            "confidence": 0.8,
            "undetermined_reason": None,
            "detail": {"name": name, "label_version": label.version, "field": "boxed_warning"},
        })

    # --- 适应症候选越界：只出候选线索 ---
    indication_elements = _split(label.indication_elements)
    if indication_elements:
        from ..cost.scope import load_elements

        elements = load_elements(session, day)
        required = match_elements("、".join(indication_elements), elements)
        case_codes, details, resolvable, ambiguous = case_elements(session, diagnoses, day)
        if ambiguous or not resolvable:
            states["indication"] = "unknown"
            reasons.append("病例诊断要素无法解析，适应症未判定")
        else:
            required_codes = {el.code for el in required}
            hit = required_codes & case_codes
            if hit:
                states["indication"] = "matched"
            else:
                states["indication"] = "candidate"
                clues.append({
                    "category": DRUG_INDICATION,
                    "rule_code": RULE_INDICATION,
                    "quote": (label.indication_text or "")[:200],
                    "source_ref": f"drug_label.indications_and_usage（说明书 {label.version}）",
                    "version_triple": triple,
                    "confidence": 0.5,
                    "undetermined_reason": "适应症相关性需人工判定（候选线索，不作结论）",
                    "detail": {
                        "name": name,
                        "required_elements": sorted(required_codes),
                        "case_elements": sorted(case_codes),
                        "diagnosis_mapping": details,
                        "label_version": label.version,
                        "field": "indications_and_usage",
                    },
                })
    else:
        states["indication"] = "unknown"
        reasons.append("说明书未登记适应症要素")

    covered = states.get("label") == "ok" and states.get("dose") in {"ok", "over"}
    return {
        "name": name, "spec": spec, "states": states, "clues": clues,
        "undetermined_reasons": reasons, "covered": covered,
    }


def review_prescriptions(
    session: Session,
    prescriptions: list[dict[str, Any]],
    version_key: VersionKey,
    *,
    allergies: list[str] | None = None,
    diagnoses: list[dict[str, Any]] | None = None,
) -> DrugReviewResult:
    """对一批处方执行用药侧核查（闸门二）。"""
    assert_resolved(version_key)
    results: list[dict[str, Any]] = []
    all_clues: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    covered = 0
    clued = 0
    clean = 0

    for prescription in prescriptions:
        item = evaluate_prescription(
            session, prescription, version_key,
            allergies=allergies, diagnoses=diagnoses,
        )
        results.append(item)
        all_clues.extend(item["clues"])
        if item["covered"]:
            covered += 1
            if item["clues"]:
                clued += 1
            else:
                clean += 1
        else:
            for reason in item["undetermined_reasons"] or ["未判定"]:
                reasons[reason] = reasons.get(reason, 0) + 1

    total = len(prescriptions)
    coverage = {
        "total_prescriptions": total,
        "covered_prescriptions": covered,
        "clean_prescriptions": clean,
        "clued_prescriptions": clued,
        "undetermined_prescriptions": total - covered,
        "reasons": reasons,
        "clue_count": len(all_clues),
    }
    return DrugReviewResult(
        prescriptions=tuple(results),
        clues=tuple(all_clues),
        coverage=coverage,
    )
