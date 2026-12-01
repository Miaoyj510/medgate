"""版本差异比对与影响面分析（增量 1.13，FR-RULE-03）。

对应 PRD 6.4 FR-RULE-03：目录 / 编码 / 价格 / 分组的版本差异比对，
产出「受影响规则、在途案件、科室、药品目录、已签核历史件」四类影响面。

影响面分析是**版本切换前必做**的：换版不是"改个版本号"，
而是"哪些规则要重跑、哪些在途件要重判、哪些历史件要留档"。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    CASE_ARCHIVED,
    CASE_G1_BOTH_SIGNED,
    CASE_G1_REJECTED,
    CatalogEntry,
    CaseRecord,
    RuleCandidate,
)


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


def _load_json(text: str | None) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _entry_identifiers(session: Session, names: set[str]) -> dict[str, set[str]]:
    """通用名 → 该药品在数据里的全部标识（通用名、院内码、医保码）。

    目录 diff 的粒度是「通用名 / 剂型 / 规格」，而候选规则锚定的是
    **编码**（`code_anchors` 存 XY0002 这类院内码）。不在这里把两边
    对齐，"受影响规则" 这个维度就永远是空的（R8-B7）。
    """
    from ..models import CodeMappingLink

    out: dict[str, set[str]] = {name: {name} for name in names if name}
    if not names:
        return out
    rows = session.scalars(
        select(CodeMappingLink).where(CodeMappingLink.local_name.in_(sorted(names)))
    ).all()
    for row in rows:
        bucket = out.setdefault(row.local_name, {row.local_name})
        if row.local_code:
            bucket.add(row.local_code)
        if row.code:
            bucket.add(row.code)
    return out


def impact_analysis(
    session: Session, from_version: str, to_version: str
) -> dict[str, Any]:
    """影响面分析：受影响规则、在途案件、科室、药品目录、已签核历史件。"""
    diff = diff_catalog_versions(session, from_version, to_version)
    touched = set(diff.added) | set(diff.removed) | set(diff.changed)
    touched_names = {item.split("/")[0] for item in touched if item}
    identifiers = _entry_identifiers(session, touched_names)
    all_tokens = {token for tokens in identifiers.values() for token in tokens}

    # 受影响规则：规则的编码锚点或规则名命中被触及药品的任一标识
    affected_rules: list[dict[str, Any]] = []
    for candidate in session.scalars(
        select(RuleCandidate).order_by(RuleCandidate.id)
    ).all():
        anchors = {
            a.strip() for a in str(candidate.code_anchors or "").replace("，", ";").split(";")
            if a.strip()
        }
        hit_tokens = sorted(anchors & all_tokens)
        hit_names = sorted({name for name in touched_names if name in (candidate.rule_name or "")})
        if not hit_tokens and not hit_names:
            continue
        affected_rules.append({
            "rule_code": candidate.rule_code,
            "rule_name": candidate.rule_name,
            "status": candidate.status,
            "classification": candidate.classification,
            "matched_by": hit_tokens or hit_names,
            "reason": "规则锚定的编码/名称指向本次版本差异触及的目录条目",
        })

    affected_names = touched_names

    # 在途案件 / 科室 / 已签核历史件：只统计**受影响**的案件
    in_flight: list[dict[str, Any]] = []
    departments: dict[str, int] = {}
    signed_history: list[dict[str, Any]] = []
    for record in session.scalars(
        select(CaseRecord).order_by(CaseRecord.id)
    ).all():
        raw = _load_json(record.raw_json) or {}
        touched_by_case = any(
            str(line.get("name") or "") in affected_names
            for line in raw.get("lines", [])
        ) or any(
            str(rx.get("name") or "") in affected_names
            for rx in raw.get("prescriptions", [])
        )
        if not touched_by_case:
            continue
        department = raw.get("department") or "未标注"
        departments[department] = departments.get(department, 0) + 1
        entry = {
            "case_id": record.case_id,
            "status": record.status,
            "round": record.round,
            "catalog_version": record.catalog_version,
            "department": department,
        }
        if record.status in (CASE_G1_BOTH_SIGNED, CASE_ARCHIVED, CASE_G1_REJECTED):
            signed_history.append(entry)
        else:
            in_flight.append(entry)

    return {
        "diff": diff.to_dict(),
        "affected_entries": sorted(touched),
        "affected_rules": affected_rules,
        "affected_rule_count": len(affected_rules),
        "in_flight_cases": in_flight,
        "in_flight_count": len(in_flight),
        "departments": departments,
        "signed_history": signed_history,
        "signed_history_count": len(signed_history),
        "note": "科室与案件只统计受影响件，未受影响件不计入（R8-B7）",
    }


