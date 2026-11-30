"""院内码 ↔ 医保码映射的导入（PRD 9.7 四套编码映射）。

一份 CSV 用「映射类型」列路由到三张表：
  药品 / 耗材 → code_mapping_link（M1 / M2）
  诊断        → diagnosis_mapping（M3，额外带要素标签）
  服务项目    → service_item_mapping（M4，额外带新旧项目对应与价格版本）

导入一律带生效区间与来源；同一院内码允许映射到多个医保码，用「主用映射」列
指明主用项，没有主用标记时判定方必须按"未唯一确定"处理，不得自动择一。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.importer import ImportReport, RowIssue, _parse_date, read_rows
from ..models import (
    MAPPING_CONSUMABLE,
    MAPPING_DRUG,
    CodeMappingLink,
    DiagnosisMapping,
    ServiceItemMapping,
)

TYPE_DRUG = "药品"
TYPE_CONSUMABLE = "耗材"
TYPE_DIAGNOSIS = "诊断"
TYPE_SERVICE = "服务项目"


def _flat(raw: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in raw.items():
        out[str(key).strip()] = "" if value is None else str(value).strip()
    return out


def import_code_links(path: str | Path, session: Session) -> ImportReport:
    """导入编码映射表。"""
    report = ImportReport(source=str(path))
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        mapping_type = row.get("映射类型") or ""
        local_code = row.get("院内编码") or ""
        local_name = row.get("院内名称") or ""
        code_system = row.get("医保编码体系") or ""
        code = row.get("医保编码") or ""
        scope_tags = row.get("要素标签") or ""
        old_code = row.get("旧项目编码") or ""
        price_version = row.get("价格版本") or ""
        source_ref = row.get("来源") or ""
        is_primary = (row.get("主用映射") or "是") not in ("否", "false", "False", "0")
        eff_from = _parse_date(row.get("生效日期") or "")
        eff_to = _parse_date(row.get("失效日期") or "")

        problems: list[RowIssue] = []
        if mapping_type not in (TYPE_DRUG, TYPE_CONSUMABLE, TYPE_DIAGNOSIS, TYPE_SERVICE):
            problems.append(RowIssue(idx, "error", "映射类型",
                                    f"未知映射类型：{mapping_type!r}（应为 药品/耗材/诊断/服务项目）", raw_row))
        if not local_code:
            problems.append(RowIssue(idx, "error", "院内编码", "缺少院内编码", raw_row))
        if mapping_type in (TYPE_DRUG, TYPE_CONSUMABLE, TYPE_SERVICE) and not code:
            problems.append(RowIssue(idx, "error", "医保编码", "缺少医保编码", raw_row))
        if mapping_type == TYPE_DIAGNOSIS and not code:
            problems.append(RowIssue(idx, "error", "医保编码", "诊断映射缺少 ICD 编码", raw_row))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期",
                                    f"生效日期无法解析：{row.get('生效日期')!r}", raw_row))
        if eff_to is None:
            problems.append(RowIssue(idx, "error", "失效日期",
                                    f"失效日期无法解析：{row.get('失效日期')!r}", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        if mapping_type in (TYPE_DRUG, TYPE_CONSUMABLE):
            kind = MAPPING_DRUG if mapping_type == TYPE_DRUG else MAPPING_CONSUMABLE
            exists = session.scalars(
                select(CodeMappingLink).where(
                    CodeMappingLink.mapping_type == kind,
                    CodeMappingLink.local_code == local_code,
                    CodeMappingLink.code == code,
                    CodeMappingLink.effective_from == eff_from,
                )
            ).first()
            if exists is None:
                session.add(CodeMappingLink(
                    mapping_type=kind, local_code=local_code, local_name=local_name or None,
                    code_system=code_system, code=code, is_primary=is_primary,
                    effective_from=eff_from, effective_to=eff_to,
                    source_ref=source_ref or None,
                ))
                report.inserted += 1
            else:
                exists.local_name = local_name or None
                exists.code_system = code_system
                exists.is_primary = is_primary
                exists.effective_to = eff_to
                if source_ref:
                    exists.source_ref = source_ref
                report.updated += 1
        elif mapping_type == TYPE_DIAGNOSIS:
            exists = session.scalars(
                select(DiagnosisMapping).where(
                    DiagnosisMapping.local_code == local_code,
                    DiagnosisMapping.icd_code == code,
                    DiagnosisMapping.effective_from == eff_from,
                )
            ).first()
            if exists is None:
                session.add(DiagnosisMapping(
                    local_code=local_code, local_name=local_name or None,
                    icd_code=code, icd_name=local_name or None,
                    scope_tags=scope_tags or None,
                    effective_from=eff_from, effective_to=eff_to,
                    source_ref=source_ref or None,
                ))
                report.inserted += 1
            else:
                exists.local_name = local_name or None
                exists.scope_tags = scope_tags or None
                exists.effective_to = eff_to
                if source_ref:
                    exists.source_ref = source_ref
                report.updated += 1
        else:
            exists = session.scalars(
                select(ServiceItemMapping).where(
                    ServiceItemMapping.local_code == local_code,
                    ServiceItemMapping.service_code == code,
                    ServiceItemMapping.effective_from == eff_from,
                )
            ).first()
            if exists is None:
                session.add(ServiceItemMapping(
                    local_code=local_code, local_name=local_name or None,
                    service_code=code, service_name=local_name or None,
                    old_service_code=old_code or None, price_version=price_version or None,
                    effective_from=eff_from, effective_to=eff_to,
                    source_ref=source_ref or None,
                ))
                report.inserted += 1
            else:
                exists.local_name = local_name or None
                exists.old_service_code = old_code or None
                exists.price_version = price_version or None
                exists.effective_to = eff_to
                if source_ref:
                    exists.source_ref = source_ref
                report.updated += 1
    session.flush()
    return report
