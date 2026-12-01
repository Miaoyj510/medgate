"""药品说明书结构化导入（增量 1.8）。

对应 PRD FR-DRUG-02：每条用药线索都要能指到说明书字段 + 版本 + 出处，
因此导入时把说明书拆成五个字段（禁忌 / 相互作用 / 剂量 / 适应症 / 黑框警告），
并保留版本与生效区间。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.importer import ImportReport, RowIssue, _parse_date, _parse_money, read_rows
from ..models import DrugLabel


def _flat(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if value is None:
            out[name] = ""
        elif isinstance(value, datetime):
            out[name] = value.date().isoformat()
        elif isinstance(value, date):
            out[name] = value.isoformat()
        else:
            out[name] = str(value).strip()
    return out


def import_drug_labels(path: str | Path, session: Session) -> ImportReport:
    """导入药品说明书结构化字段。"""
    report = ImportReport(source=str(path))
    seen: set[tuple[str, str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        generic_name = row.get("通用名") or ""
        spec = row.get("规格") or ""
        version = row.get("版本") or ""
        eff_from = _parse_date(row.get("生效日期"))
        eff_to = _parse_date(row.get("失效日期"))
        max_dose = _parse_money(row.get("每日最大剂量")) if row.get("每日最大剂量") else None

        problems: list[RowIssue] = []
        if not generic_name:
            problems.append(RowIssue(idx, "error", "通用名", "缺少通用名", raw_row))
        if not spec:
            problems.append(RowIssue(idx, "error", "规格", "缺少规格", raw_row))
        if not version:
            problems.append(RowIssue(idx, "error", "版本", "缺少说明书版本", raw_row))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期", "生效日期无法解析", raw_row))
        if eff_to is None:
            problems.append(RowIssue(idx, "error", "失效日期", "失效日期无法解析", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        key = (generic_name, spec, version)
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"说明书（{generic_name}/{spec}/{version}）在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(key)

        exists = session.scalars(
            select(DrugLabel).where(
                DrugLabel.generic_name == generic_name,
                DrugLabel.spec == spec,
                DrugLabel.version == version,
            )
        ).first()
        fields = {
            "contraindication_text": row.get("禁忌") or None,
            "allergen_keywords": row.get("过敏原关键词") or None,
            "interaction_text": row.get("相互作用") or None,
            "dosage_text": row.get("剂量说明") or None,
            "max_dose_per_day": max_dose,
            "dose_unit": row.get("剂量单位") or None,
            "indication_text": row.get("适应症") or None,
            "indication_elements": row.get("适应症要素") or None,
            "boxed_warning": row.get("黑框警告") or None,
            "effective_from": eff_from,
            "effective_to": eff_to,
            "source_ref": row.get("来源") or None,
        }
        if exists is None:
            session.add(DrugLabel(generic_name=generic_name, spec=spec, version=version, **fields))
            report.inserted += 1
        else:
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            report.updated += 1
    session.flush()
    return report
