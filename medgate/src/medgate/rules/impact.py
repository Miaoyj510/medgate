"""版本差异比对与影响面分析（增量 1.13，FR-RULE-03）。

对应 PRD 6.4 FR-RULE-03：目录 / 编码 / 价格 / 分组的版本差异比对，
产出「受影响规则、在途案件、科室、药品目录、已签核历史件」四类影响面。

影响面分析是**版本切换前必做**的：换版不是"改个版本号"，
而是"哪些规则要重跑、哪些在途件要重判、哪些历史件要留档"。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import CatalogEntry, CaseRecord, RuleCandidate


@dataclass(frozen=True)
class VersionDiff:
    """两个目录版本之间的差异。"""

    from_version: str = ""
    to_version: str = ""
    added: tuple[str, ...] = ()        # 新增条目（通用名/剂型/规格）
    removed: tuple[str, ...] = ()      # 调出条目
    changed: tuple[str, ...] = ()      # 支付范围或限价变化的条目
    unchanged: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_version": self.from_version,
            "to_version": self.to_version,
            "added": list(self.added),
            "removed": list(self.removed),
            "changed": list(self.changed),
            "unchanged": self.unchanged,
        }


def _key(entry: CatalogEntry) -> str:
    return f"{entry.generic_name}/{entry.dosage_form}/{entry.spec}"


def diff_catalog_versions(
    session: Session, from_version: str, to_version: str
) -> VersionDiff:
    """目录版本差异比对（FR-RULE-03 的目录线）。"""
    def _load(version: str) -> dict[str, CatalogEntry]:
        rows = session.scalars(
            select(CatalogEntry).where(CatalogEntry.catalog_version == version)
        ).all()
        return {_key(row): row for row in rows}

    old = _load(from_version)
    new = _load(to_version)
    added = tuple(sorted(set(new) - set(old)))
    removed = tuple(sorted(set(old) - set(new)))
    changed: list[str] = []
    unchanged = 0
    for key in sorted(set(old) & set(new)):
        a, b = old[key], new[key]
        if (a.restriction_text or "") != (b.restriction_text or "") or \
           (a.limit_price or "") != (b.limit_price or "") or \
           a.class_flag != b.class_flag:
            changed.append(key)
        else:
            unchanged += 1
    return VersionDiff(
        from_version=from_version, to_version=to_version,
        added=added, removed=removed, changed=tuple(changed), unchanged=unchanged,
    )


def impact_analysis(
    session: Session, from_version: str, to_version: str
) -> dict[str, Any]:
    """影响面分析：受影响规则、在途案件、科室、药品目录、已签核历史件。"""
    diff = diff_catalog_versions(session, from_version, to_version)
    touched = set(diff.added) | set(diff.removed) | set(diff.changed)

    # 受影响规则：规则族或编码锚点指向被触及的条目
    affected_rules: list[dict[str, Any]] = []
    for candidate in session.scalars(select(RuleCandidate)).all():
        anchors = (candidate.code_anchors or "")
        family = candidate.rule_family or ""
        hit = None
        for item in touched:
            name = item.split("/")[0]
            if name and (name in anchors or family and family in item):
                hit = item
                break
        if hit:
            affected_rules.append({
                "rule_code": candidate.rule_code,
                "rule_name": candidate.rule_name,
                "status": candidate.status,
                "classification": candidate.classification,
                "reason": f"触及条目 {hit}",
            })

    # 在途案件 / 科室 / 已签核历史件
    in_flight: list[dict[str, Any]] = []
    departments: dict[str, int] = {}
    signed_history: list[dict[str, Any]] = []
    for record in session.scalars(select(CaseRecord)).all():
        touched_by_case = False
        raw = {}
        try:
            import json
            raw = json.loads(record.raw_json or "{}")
        except (json.JSONDecodeError, ValueError):
            raw = {}
        for line in raw.get("lines", []):
            for item in touched:
                if item.startswith(f"{line.get('name')}/"):
                    touched_by_case = True
                    break
            if touched_by_case:
                break
        department = raw.get("department") or "未标注"
        departments[department] = departments.get(department, 0) + 1
        if touched_by_case:
            entry = {
                "case_id": record.case_id,
                "status": record.status,
                "catalog_version": record.catalog_version,
                "department": department,
            }
            if record.status in ("G1_BOTH_SIGNED", "ARCHIVED", "G1_REJECTED"):
                signed_history.append(entry)
            else:
                in_flight.append(entry)

    return {
        "diff": diff.to_dict(),
        "affected_rules": affected_rules,
        "affected_rule_count": len(affected_rules),
        "in_flight_cases": in_flight,
        "in_flight_count": len(in_flight),
        "departments": departments,
        "signed_history": signed_history,
        "signed_history_count": len(signed_history),
    }
