"""院内码 ↔ 医保码映射的导入（PRD 9.7 四套编码映射）。

一份 CSV 用「映射类型」列路由到三张表：
  药品 / 耗材 → code_mapping_link（M1 / M2）
  诊断        → diagnosis_mapping（M3，额外带要素标签）
  服务项目    → service_item_mapping（M4，额外带新旧项目对应与价格版本）

导入一律带生效区间与来源；同一院内码允许映射到多个医保码，用「主用映射」列
指明主用项，没有主用标记时判定方必须按"未唯一确定"处理，不得自动择一。
"""

from __future__ import annotations

from datetime import date, datetime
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


KNOWN_COLUMNS = {
    "映射类型", "院内编码", "院内名称", "医保编码体系", "医保编码", "医保名称",
    "要素标签", "旧项目编码", "价格版本", "主用映射", "生效日期", "失效日期", "来源",
}


def _flat(raw: dict[str, Any]) -> dict[str, Any]:
    """按原表头取值；**日期对象保留原样**（Excel 日期单元格不能被 str() 成
    "2026-01-01 00:00:00"，否则后面的日期解析会整批失败，R2-B1）。"""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if value is None:
            out[name] = ""
        elif isinstance(value, str):
            out[name] = value.strip()
        elif isinstance(value, datetime):
            out[name] = value.date()
        elif isinstance(value, date):
            out[name] = value
        else:
            out[name] = str(value).strip()
    return out


def import_code_links(path: str | Path, session: Session) -> ImportReport:
    """导入编码映射表。"""
    report = ImportReport(source=str(path))
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        unknown = sorted(k for k in row if k and k not in KNOWN_COLUMNS)
        if unknown:
            # 表头写错（如「医保代码」）现在会静默导入空值，报告却一切正常（R3-B6）
            report.issues.append(RowIssue(
                idx, "warning", "unknown_columns",
                f"未识别的列（已忽略）：{'、'.join(unknown)}", raw_row,
            ))
        mapping_type = row.get("映射类型") or ""
        local_code = row.get("院内编码") or ""
        local_name = row.get("院内名称") or ""
        code_system = row.get("医保编码体系") or ""
        code = row.get("医保编码") or ""
        std_name = row.get("医保名称") or ""      # 医保标准名，不能拿院内名顶包（R3-B6）
        scope_tags = row.get("要素标签") or ""
        old_code = row.get("旧项目编码") or ""
        price_version = row.get("价格版本") or ""
        source_ref = row.get("来源") or ""
        # 「主用映射」留空 **不等于** 主用。
        # 此前 `(row.get("主用映射") or "是")` 让"一条标否 + 一条留空"被当成
        # 主用唯一确定 —— 与本文件 docstring「没有主用标记须按未唯一确定」相反，
        # 方向是**放行**（R10-B10）。
        # 留空按"未声明主用"处理：落为非主用 + 导入报告进治理待办。
        _primary_raw = str(row.get("主用映射") or "").strip()
        if _primary_raw == "":
            is_primary = False
            report.issues.append(RowIssue(
                idx, "warning", "主用映射",
                "「主用映射」留空：按未声明主用处理（判定方按未唯一确定核对），"
                "请显式标注「是/否」",
                raw_row,
            ))
        else:
            is_primary = _primary_raw not in ("否", "false", "False", "0", "no", "NO")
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
                    icd_code=code, icd_name=std_name or None,
                    scope_tags=scope_tags or None,
                    effective_from=eff_from, effective_to=eff_to,
                    source_ref=source_ref or None,
                ))
                report.inserted += 1
            else:
                exists.local_name = local_name or None
                exists.icd_name = std_name or None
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
                    service_code=code, service_name=std_name or None,
                    old_service_code=old_code or None, price_version=price_version or None,
                    effective_from=eff_from, effective_to=eff_to,
                    source_ref=source_ref or None,
                ))
                report.inserted += 1
            else:
                exists.local_name = local_name or None
                exists.service_name = std_name or None
                exists.old_service_code = old_code or None
                exists.price_version = price_version or None
                exists.effective_to = eff_to
                if source_ref:
                    exists.source_ref = source_ref
                report.updated += 1
    session.flush()
    return report

PRICE_ITEM_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "old_code": ("旧项目编码", "旧项目号", "old_code"),
    "new_code": ("新项目编码", "新项目号", "new_code"),
    "old_name": ("旧项目名称", "old_name"),
    "new_name": ("新项目名称", "new_name"),
    "guide_batch": ("立项指南批次", "指南批次", "guide_batch"),
    "effective_from": ("生效日期", "开始日期"),
    "effective_to": ("失效日期", "结束日期"),
    "source_ref": ("来源", "数据来源", "出处"),
}


def import_price_item_mappings(path: str | Path, session: Session) -> ImportReport:
    """导入立项指南的**新旧项目映射**（FR-COST-08）。

    立项指南已印发 17 批并附新项目 ↔ 旧项目映射表；价格项目跨版本对齐靠这张表。
    """
    from ..models import PriceItemMapping

    report = ImportReport(source=str(path))
    seen: set[tuple[str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row: dict[str, Any] = {}
        for key, value in raw_row.items():
            name = str(key).strip()
            internal = None
            for field, aliases in PRICE_ITEM_FIELD_ALIASES.items():
                if name in aliases:
                    internal = field
                    break
            if internal is None:
                continue
            row[internal] = "" if value is None else str(value).strip()
        old_code = row.get("old_code") or ""
        new_code = row.get("new_code") or ""
        problems: list[RowIssue] = []
        if not old_code:
            problems.append(RowIssue(idx, "error", "旧项目编码", "缺少旧项目编码", raw_row))
        if not new_code:
            problems.append(RowIssue(idx, "error", "新项目编码", "缺少新项目编码", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        key = (old_code, row.get("guide_batch") or "")
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"旧项目 {old_code} 在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(key)
        exists = session.scalars(
            select(PriceItemMapping).where(
                PriceItemMapping.old_code == old_code,
                PriceItemMapping.guide_batch == (row.get("guide_batch") or None),
            )
        ).first()
        fields = {
            "new_code": new_code,
            "old_name": row.get("old_name") or None,
            "new_name": row.get("new_name") or None,
            "effective_from": _parse_date(row.get("effective_from")),
            "effective_to": _parse_date(row.get("effective_to")),
            "source_ref": row.get("source_ref") or None,
        }
        if exists is None:
            session.add(PriceItemMapping(old_code=old_code,
                                         guide_batch=row.get("guide_batch") or None,
                                         **fields))
            report.inserted += 1
        else:
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            report.updated += 1
    session.flush()
    return report
