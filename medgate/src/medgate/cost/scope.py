"""限定支付范围要素比对（增量 1.6）。

对应 PRD FR-COST-02：目录备注里的限定条件（如「限用于 2 型糖尿病患者」）
要与病例诊断要素做**结构化比对**，输出命中与未命中的具体条款关键词。

核心纪律——**四种状态，只有一种能出"不符"结论**：

  not_restricted 目录条目没有限定支付范围        → 无条件，无线索
  matched        限定要素已覆盖且有交集          → 条件满足，无线索
  not_matched    限定要素已覆盖但无交集          → 「支付范围不符」线索
  unknown        限定要素涉及的病种未登记        → **未判定，不出结论**

unknown 之所以不能当 not_matched：把"我们不知道这个病种算不算"说成"不符合条件"，
就是凭空造出一条会影响医师与医保办的拒付线索。宁可说不知道。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import DiagnosisMapping

SCOPE_NOT_RESTRICTED = "not_restricted"
SCOPE_MATCHED = "matched"
SCOPE_NOT_MATCHED = "not_matched"
SCOPE_UNKNOWN = "unknown"

CATEGORY_SCOPE = "支付范围不符"
RULE_SCOPE = "COST-SCOPE-002"

_NOISE = re.compile(r"[\s　·、,，;；:：()（）\[\]【】/\\|-]")


def _norm(text: str | None) -> str:
    """归一：去掉空白与常见分隔符，避免「2 型糖尿病」与「2型糖尿病」对不上。"""
    if not text:
        return ""
    return _NOISE.sub("", str(text)).lower()


def _split_tags(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in str(value).replace("，", ",").split(",") if part.strip()]


def known_scope_elements(session: Session) -> set[str]:
    """已登记的限定要素词典（来自诊断映射的 scope_tags）。"""
    elements: set[str] = set()
    for row in session.scalars(select(DiagnosisMapping)).all():
        elements.update(_split_tags(row.scope_tags))
    return elements


def required_elements(restriction_text: str | None, known: set[str]) -> set[str]:
    """目录限定条款里涉及的要素（只取词典里登记过的，避免把噪声当要素）。"""
    text = _norm(restriction_text)
    if not text:
        return set()
    found: set[str] = set()
    for element in known:
        if _norm(element) and _norm(element) in text:
            found.add(element)
    return found


def case_elements(
    session: Session, diagnoses: list[dict[str, Any]]
) -> tuple[set[str], list[str]]:
    """病例诊断要素：诊断名 + ICD 码 + 诊断映射带出的 scope_tags。

    返回 (要素集合, 明细列表)。诊断可以给 local_code / icd_code / name / tags。
    """
    elements: set[str] = set()
    details: list[str] = []
    for item in diagnoses or []:
        name = str(item.get("name") or "").strip()
        icd_code = str(item.get("icd_code") or "").strip()
        local_code = str(item.get("local_code") or "").strip()
        tags = _split_tags(item.get("tags"))
        if name:
            elements.add(name)
        if icd_code:
            elements.add(icd_code)
        elements.update(tags)
        if local_code:
            mapping = session.scalars(
                select(DiagnosisMapping).where(DiagnosisMapping.local_code == local_code)
            ).first()
            if mapping is not None:
                elements.add(mapping.icd_code)
                elements.update(_split_tags(mapping.scope_tags))
                details.append(f"{local_code}→{mapping.icd_code}"
                                f"{'/' + ','.join(_split_tags(mapping.scope_tags)) if mapping.scope_tags else ''}")
    return elements, details


@dataclass(frozen=True)
class ScopeEvaluation:
    """限定支付范围比对结果。"""

    state: str
    restriction_text: str | None = None
    required: tuple[str, ...] = ()
    hit: tuple[str, ...] = ()
    missed: tuple[str, ...] = ()
    case_elements: tuple[str, ...] = ()
    reason: str | None = None
    clue: dict[str, Any] | None = None

    @property
    def determined(self) -> bool:
        """是否已完成判定（未判定不算）。"""
        return self.state in (SCOPE_NOT_RESTRICTED, SCOPE_MATCHED, SCOPE_NOT_MATCHED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "restriction_text": self.restriction_text,
            "required": list(self.required),
            "hit": list(self.hit),
            "missed": list(self.missed),
            "case_elements": list(self.case_elements),
            "reason": self.reason,
            "clue": self.clue,
        }


def evaluate_scope(
    session: Session,
    *,
    restriction_text: str | None,
    diagnoses: list[dict[str, Any]],
    version_triple: str,
    source_ref: str | None = None,
) -> ScopeEvaluation:
    """比对限定支付范围与病例诊断要素。"""
    text = (restriction_text or "").strip()
    if not text:
        return ScopeEvaluation(state=SCOPE_NOT_RESTRICTED, restriction_text=None)

    known = known_scope_elements(session)
    required = required_elements(text, known)
    if not required:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            reason="限定条款涉及的病种要素未登记，无法判断是否满足（未判定，不出结论）",
        )

    case_set, details = case_elements(session, diagnoses)
    norm_case = {_norm(e) for e in case_set}
    hit = {e for e in required if _norm(e) in norm_case}
    missed = {e for e in required if _norm(e) not in norm_case}

    if hit:
        return ScopeEvaluation(
            state=SCOPE_MATCHED, restriction_text=text,
            required=tuple(sorted(required)), hit=tuple(sorted(hit)),
            missed=tuple(sorted(missed)), case_elements=tuple(sorted(case_set)),
        )

    clue = {
        "category": CATEGORY_SCOPE,
        "rule_code": RULE_SCOPE,
        "quote": text,
        "source_ref": source_ref or "医保目录限定支付范围（备注列）",
        "version_triple": version_triple,
        "confidence": 0.85,
        "undetermined_reason": None,
        "detail": {
            "required_elements": sorted(required),
            "missed_elements": sorted(missed),
            "case_elements": sorted(case_set),
            "diagnosis_mapping": details,
        },
    }
    return ScopeEvaluation(
        state=SCOPE_NOT_MATCHED, restriction_text=text,
        required=tuple(sorted(required)), hit=(), missed=tuple(sorted(missed)),
        case_elements=tuple(sorted(case_set)),
        reason="限定条件涉及的全部要素均未在病例诊断中出现",
        clue=clue,
    )
