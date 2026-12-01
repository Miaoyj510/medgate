"""DDI 相互作用判定（增量 1.9）。

对应 PRD FR-DRUG-01（药物相互作用，含严重程度与机制）、FR-DRUG-02（出处）、
FR-DRUG-05（严重程度分级采用数据自带分级 + 管理策略）、9.3（DDI 关系索引）。

三条纪律：

  1. **只认数据**：两个药之间有没有相互作用、严重到什么程度、有哪些管理策略，
     全部来自 DDI 库。不允许模型凭常识断言"这两个药有相互作用"。
  2. **查不到 ≠ 没有**：`ddi_scope` 记录了每个库版本覆盖哪些通用名。
     两个药都在覆盖范围内却查不到规则 → 「无已知相互作用」（已核，无线索）；
     任一药不在覆盖范围内 → **未判定**，进治理待办，不出"没有相互作用"的结论。
  3. **多版本不择一**：同一天命中多条规则（不同库版本 / 重叠区间）→
     判未判定，不静默取一条。
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.version import VersionKey
from ..common.time import valid_at
from ..codes import (
    DRUG_INTERACTION,
    GROUP_ADVISORY,
    GROUP_VIOLATION,
    GOV_DDI_NOT_COVERED,
    RULE_INTERACTION,
    SUBJECT_DRUG_PAIR,
)
from ..models import (
    SEVERITY_CONTRAINDICATED,
    SEVERITY_FORBIDDEN,
    SEVERITY_MILD,
    SEVERITY_MODERATE,
    SEVERITY_SEVERE,
    DdiRule,
    DdiScope,
)

# 严重程度 → (线索分组, 置信度)
SEVERITY_PROFILE: dict[str, tuple[str, float]] = {
    SEVERITY_FORBIDDEN: (GROUP_VIOLATION, 0.95),
    SEVERITY_CONTRAINDICATED: (GROUP_VIOLATION, 0.95),
    SEVERITY_SEVERE: (GROUP_VIOLATION, 0.9),
    SEVERITY_MODERATE: (GROUP_ADVISORY, 0.7),
    SEVERITY_MILD: (GROUP_ADVISORY, 0.5),
}


@dataclass(frozen=True)
class DdiFinding:
    """一条药品对的相互作用发现。"""

    drug_a: str
    drug_b: str
    severity: str
    mechanism: str | None
    management: str | None
    library_version: str
    source_ref: str | None
    effective_from: Any
    effective_to: Any

    @property
    def subject_ref(self) -> str:
        return f"{self.drug_a}+{self.drug_b}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "drug_a": self.drug_a,
            "drug_b": self.drug_b,
            "severity": self.severity,
            "mechanism": self.mechanism,
            "management": self.management,
            "library_version": self.library_version,
            "source_ref": self.source_ref,
            "effective_from": self.effective_from.isoformat() if self.effective_from else None,
            "effective_to": self.effective_to.isoformat() if self.effective_to else None,
        }


def _active_libraries(session: Session, day) -> list[str]:
    """当天有生效规则的库版本（按版本名升序，确定性）。"""
    rows = session.scalars(select(DdiRule)).all()
    return sorted({r.library_version for r in rows
                   if valid_at(day, r.effective_from, r.effective_to)})


def _covered_names(session: Session, libraries: list[str]) -> dict[str, set[str]]:
    """每个库版本覆盖的通用名。"""
    if not libraries:
        return {}
    rows = session.scalars(
        select(DdiScope).where(DdiScope.library_version.in_(libraries))
    ).all()
    out: dict[str, set[str]] = {lib: set() for lib in libraries}
    for row in rows:
        out.setdefault(row.library_version, set()).add(row.generic_name)
    return out


def _find_pair_rules(session: Session, pair: tuple[str, str], day) -> list[DdiRule]:
    drug_a, drug_b = pair
    rows = session.scalars(
        select(DdiRule).where(
            ((DdiRule.drug_a == drug_a) & (DdiRule.drug_b == drug_b))
            | ((DdiRule.drug_a == drug_b) & (DdiRule.drug_b == drug_a))
        )
    ).all()
    return [r for r in rows if valid_at(day, r.effective_from, r.effective_to)]


def evaluate_ddi(
    session: Session,
    resolved_drugs: list[tuple[str, str]],
    version_key: VersionKey,
) -> dict[str, Any]:
    """对案件内所有药品两两做相互作用判定。

    `resolved_drugs` 是 [(处方号, 通用名)]，通用名须已由名称归一确定。
    """
    day = version_key.service_date
    triple = version_key.version_triple

    names = sorted({name for _rx, name in resolved_drugs if name})
    libraries = _active_libraries(session, day)
    covered = _covered_names(session, libraries)

    clues: list[dict[str, Any]] = []
    governance: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    findings: list[DdiFinding] = []
    pairs_total = 0
    pairs_checked = 0
    seen_governance: set[tuple[str, str]] = set()

    for pair in combinations(names, 2):
        pairs_total += 1
        rules = _find_pair_rules(session, pair, day)
        if rules:
            severities = {r.severity for r in rules}
            if len(severities) > 1:
                reason = (
                    f"药品对（{pair[0]}/{pair[1]}）命中多条规则且严重程度不一致，未判定"
                )
                reasons[reason] = reasons.get(reason, 0) + 1
                governance.append({
                    "category": GOV_DDI_NOT_COVERED,
                    "subject": f"{pair[0]}+{pair[1]}",
                    "reason": reason,
                    "hint": "核对 DDI 库版本区间，避免同日多条规则重叠",
                })
                continue
            rule = sorted(
                rules,
                key=lambda r: (r.library_version, r.effective_from, r.id),
            )[0]
            group, confidence = SEVERITY_PROFILE.get(rule.severity, (GROUP_ADVISORY, 0.6))
            finding = DdiFinding(
                drug_a=pair[0], drug_b=pair[1], severity=rule.severity,
                mechanism=rule.mechanism, management=rule.management,
                library_version=rule.library_version, source_ref=rule.source_ref,
                effective_from=rule.effective_from, effective_to=rule.effective_to,
            )
            findings.append(finding)
            pairs_checked += 1
            clues.append({
                "category": DRUG_INTERACTION,
                "rule_code": RULE_INTERACTION,
                "group": group,
                "subject_type": SUBJECT_DRUG_PAIR,
                "subject_ref": finding.subject_ref,
                "quote": (rule.mechanism or "")[:300],
                "source_ref": rule.source_ref or f"ddi_rule（DDI 库 {rule.library_version}）",
                "version_triple": triple,
                "confidence": confidence,
                "undetermined_reason": None,
                "detail": {
                    "drug_a": pair[0],
                    "drug_b": pair[1],
                    "severity": rule.severity,
                    "mechanism": rule.mechanism,
                    "management": rule.management,
                    "library_version": rule.library_version,
                    "field": "drug_interactions",
                    "rx_refs": [rx for rx, name in resolved_drugs
                                if name in (pair[0], pair[1])],
                },
            })
            continue

        # 没有规则：区分"库覆盖了且确实没有"与"库没覆盖"
        in_scope = [
            lib for lib in libraries
            if pair[0] in covered.get(lib, set()) and pair[1] in covered.get(lib, set())
        ]
        if in_scope:
            pairs_checked += 1
            continue
        reason = (
            f"药品对（{pair[0]}/{pair[1]}）不在 DDI 库覆盖范围内，是否存在相互作用未判定"
        )
        reasons[reason] = reasons.get(reason, 0) + 1
        key = (pair[0], pair[1])
        if key not in seen_governance:
            seen_governance.add(key)
            governance.append({
                "category": GOV_DDI_NOT_COVERED,
                "subject": f"{pair[0]}+{pair[1]}",
                "reason": reason,
                "hint": "在 DDI 库覆盖范围表中补录该药品，或接入覆盖更完整的库版本",
            })

    if not libraries and names:
        reason = "当天没有生效的 DDI 库版本，药物相互作用未判定"
        reasons[reason] = reasons.get(reason, 0) + 1

    return {
        "clues": clues,
        "findings": [f.to_dict() for f in findings],
        "pairs_total": pairs_total,
        "pairs_checked": pairs_checked,
        "pairs_undetermined": pairs_total - pairs_checked,
        "reasons": reasons,
        "governance_backlog": governance,
        "libraries": libraries,
    }
