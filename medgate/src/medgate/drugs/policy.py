"""用药侧参考数据的读取与策略解析（增量 1.17）。

把"读表 + 兜底"集中在一处，判定层只管调用：
  · 严重程度 → 处置分组（FR-DRUG-05），表里没有就回落到代码里的保守默认；
  · 高警示药品（FR-DRUG-04）、适应症字典（FR-DRUG-03）、院内约束（FR-DRUG-07）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    HighAlertDrug,
    HospitalConstraint,
    IndicationCatalog,
    SeverityPolicy,
)


@dataclass(frozen=True)
class SeverityDecision:
    """某个严重程度在**当前院内策略**下怎么处置。"""

    severity: str
    group: str
    confidence: float
    management_hint: str | None = None
    require_action: bool = True
    source: str = "代码默认策略"

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity, "group": self.group,
            "confidence": self.confidence, "management_hint": self.management_hint,
            "require_action": self.require_action, "source": self.source,
        }


def severity_decision(
    session: Session, severity: str, day: date
) -> SeverityDecision:
    """FR-DRUG-05：严重程度 → 处置策略。表里没有就回落到保守默认。"""
    from .ddi import SEVERITY_PROFILE

    default_group, default_confidence = SEVERITY_PROFILE.get(
        severity, ("advisory", 0.6))
    row = session.scalars(
        select(SeverityPolicy).where(SeverityPolicy.severity == severity)
    ).first()
    if row is None:
        return SeverityDecision(
            severity=severity, group=default_group, confidence=default_confidence,
            source="代码默认策略（severity_policy 未登记该分级）",
        )
    if row.effective_from and row.effective_from > day:
        return SeverityDecision(
            severity=severity, group=default_group, confidence=default_confidence,
            source="代码默认策略（院内策略尚未生效）",
        )
    if row.effective_to and row.effective_to < day:
        return SeverityDecision(
            severity=severity, group=default_group, confidence=default_confidence,
            source="代码默认策略（院内策略已失效）",
        )
    return SeverityDecision(
        severity=severity, group=row.group or default_group,
        confidence=max(default_confidence, 0.5) if row.require_action
        else min(default_confidence, 0.5),
        management_hint=row.management_hint,
        require_action=bool(row.require_action),
        source=row.source_ref or "院内 severity_policy",
    )


def high_alert_drugs(
    session: Session, generic_name: str | None, day: date
) -> list[HighAlertDrug]:
    """FR-DRUG-04：命中的高警示药品（按通用名，剂型/规格为空表示不限）。"""
    if not generic_name:
        return []
    rows = session.scalars(
        select(HighAlertDrug).where(HighAlertDrug.generic_name == generic_name)
        .order_by(HighAlertDrug.id)
    ).all()
    return [
        r for r in rows
        if r.effective_from <= day and (r.effective_to is None or r.effective_to >= day)
    ]


def indication_entries(
    session: Session, generic_name: str | None, day: date
) -> list[IndicationCatalog]:
    """FR-DRUG-03：药品 → 适应症要素 + ICD 建议对照。"""
    if not generic_name:
        return []
    rows = session.scalars(
        select(IndicationCatalog).where(
            IndicationCatalog.generic_name == generic_name
        ).order_by(IndicationCatalog.id)
    ).all()
    return [
        r for r in rows
        if r.effective_from <= day and (r.effective_to is None or r.effective_to >= day)
    ]


def hospital_constraints(
    session: Session, generic_name: str | None, day: date
) -> list[HospitalConstraint]:
    """FR-DRUG-07：适用于该药品的院内约束（scope 为空表示全院适用）。"""
    rows = session.scalars(
        select(HospitalConstraint).order_by(HospitalConstraint.id)
    ).all()
    out: list[HospitalConstraint] = []
    for row in rows:
        if row.effective_from and row.effective_from > day:
            continue
        if row.effective_to and row.effective_to < day:
            continue
        scope = [s.strip() for s in (row.scope or "").replace("，", ",").split(",")
                 if s.strip()]
        if scope and (not generic_name or generic_name not in scope):
            continue
        out.append(row)
    return out
