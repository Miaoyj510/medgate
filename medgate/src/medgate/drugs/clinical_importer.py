"""临床侧参考数据导入（增量 1.17）。

四份参考数据各有各的语义，但共用同一套纪律：
**必填字段缺失 → error 不入库；生效区间缺失 → error；来源必填**。
院内数据没有出处就不能进审核结论。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.importer import ImportReport, RowIssue, _parse_date, read_rows
from ..models import (
    HighAlertDrug,
    HospitalConstraint,
    IndicationCatalog,
    SeverityPolicy,
)

INDICATION_ALIASES = {
    "generic_name": ("通用名", "药品通用名"),
    "dosage_form": ("剂型",),
    "spec": ("规格",),
    "indication_elements": ("适应症要素", "要素"),
    "icd_codes": ("ICD编码", "ICD-10", "建议对照ICD"),
    "source_ref": ("来源", "出处"),
    "effective_from": ("生效日期",),
    "effective_to": ("失效日期",),
}

HIGH_ALERT_ALIASES = {
    "generic_name": ("通用名", "药品通用名"),
    "dosage_form": ("剂型",),
    "spec": ("规格",),
    "require_boxed_warning": ("强制输出黑框警告", "强制提示"),
    "source_ref": ("来源", "出处"),
    "version": ("版本", "清单版本"),
    "effective_from": ("生效日期",),
    "effective_to": ("失效日期",),
}

SEVERITY_ALIASES = {
    "severity": ("严重程度", "分级"),
    "group": ("处置分组", "分组"),
    "priority": ("优先级",),
    "require_action": ("需要处置",),
    "management_hint": ("管理策略", "处置提示"),
    "source_ref": ("来源", "出处"),
    "effective_from": ("生效日期",),
    "effective_to": ("失效日期",),
}

CONSTRAINT_ALIASES = {
    "kind": ("类型", "约束类型"),
    "title": ("标题", "名称"),
    "content": ("内容",),
    "scope": ("适用药品", "适用范围"),
    "source_ref": ("来源", "出处"),
    "version": ("版本",),
    "region_code": ("属地", "统筹区"),
    "effective_from": ("生效日期",),
    "effective_to": ("失效日期",),
}


def _row(raw: dict[str, Any], aliases: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key).strip()
        for field, names in aliases.items():
            if name in names:
                out[field] = "" if value is None else str(value).strip()
                break
    return out


def _truthy(value: str) -> bool:
    return str(value).strip().lower() in ("1", "true", "是", "yes", "y")


def import_indications(path: str | Path, session: Session) -> ImportReport:
    """导入药品 → 适应症 / ICD 建议对照（FR-DRUG-03）。"""
    report = ImportReport(source=str(path))
    for idx, raw in read_rows(path):
        report.total_rows += 1
        row = _row(raw, INDICATION_ALIASES)
        name = row.get("generic_name") or ""
        eff_from = _parse_date(row.get("effective_from"))
        problems = []
        if not name:
            problems.append(RowIssue(idx, "error", "通用名", "缺少通用名", raw))
        if not (row.get("indication_elements") or row.get("icd_codes")):
            problems.append(RowIssue(idx, "error", "适应症要素",
                                      "适应症要素与 ICD 对照至少要有一项", raw))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期", "缺少生效日期", raw))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        exists = session.scalars(
            select(IndicationCatalog).where(
                IndicationCatalog.generic_name == name,
                IndicationCatalog.dosage_form == (row.get("dosage_form") or None),
                IndicationCatalog.spec == (row.get("spec") or None),
                IndicationCatalog.effective_from == eff_from,
            )
        ).first()
        fields = {
            "indication_elements": row.get("indication_elements") or None,
            "icd_codes": row.get("icd_codes") or None,
            "source_ref": row.get("source_ref") or None,
            "effective_to": _parse_date(row.get("effective_to")),
        }
        if exists is None:
            session.add(IndicationCatalog(
                generic_name=name,
                dosage_form=row.get("dosage_form") or None,
                spec=row.get("spec") or None,
                effective_from=eff_from, **fields))
            report.inserted += 1
        else:
            for field, value in fields.items():
                setattr(exists, field, value)
            report.updated += 1
    session.flush()
    return report


def import_high_alert_drugs(path: str | Path, session: Session) -> ImportReport:
    """导入院内高警示药品清单（FR-DRUG-04）。"""
    report = ImportReport(source=str(path))
    for idx, raw in read_rows(path):
        report.total_rows += 1
        row = _row(raw, HIGH_ALERT_ALIASES)
        name = row.get("generic_name") or ""
        eff_from = _parse_date(row.get("effective_from"))
        problems = []
        if not name:
            problems.append(RowIssue(idx, "error", "通用名", "缺少通用名", raw))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期", "缺少生效日期", raw))
        if not row.get("source_ref"):
            problems.append(RowIssue(idx, "error", "来源",
                                      "高警示清单必须标注来源（无可出处的清单不进审核结论）", raw))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        exists = session.scalars(
            select(HighAlertDrug).where(
                HighAlertDrug.generic_name == name,
                HighAlertDrug.dosage_form == (row.get("dosage_form") or None),
                HighAlertDrug.spec == (row.get("spec") or None),
                HighAlertDrug.effective_from == eff_from,
            )
        ).first()
        fields = {
            "require_boxed_warning": _truthy(row.get("require_boxed_warning") or "是"),
            "source_ref": row.get("source_ref") or None,
            "version": row.get("version") or None,
            "effective_to": _parse_date(row.get("effective_to")),
        }
        if exists is None:
            session.add(HighAlertDrug(
                generic_name=name,
                dosage_form=row.get("dosage_form") or None,
                spec=row.get("spec") or None,
                effective_from=eff_from, **fields))
            report.inserted += 1
        else:
            for field, value in fields.items():
                setattr(exists, field, value)
            report.updated += 1
    session.flush()
    return report


def import_severity_policies(path: str | Path, session: Session) -> ImportReport:
    """导入严重程度 → 处置策略（FR-DRUG-05）。"""
    report = ImportReport(source=str(path))
    from ..models import SEVERITIES

    for idx, raw in read_rows(path):
        report.total_rows += 1
        row = _row(raw, SEVERITY_ALIASES)
        severity = row.get("severity") or ""
        problems = []
        if severity not in SEVERITIES:
            problems.append(RowIssue(idx, "error", "严重程度",
                                      f"严重程度「{severity}」不在受控分级内", raw))
        group = row.get("group") or ""
        if group and group not in ("violation", "advisory", "candidate"):
            problems.append(RowIssue(idx, "error", "处置分组",
                                      f"处置分组「{group}」不合法", raw))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        exists = session.scalars(
            select(SeverityPolicy).where(SeverityPolicy.severity == severity)
        ).first()
        fields = {
            "group": group or "violation",
            "priority": int(row["priority"]) if (row.get("priority") or "").isdigit() else 50,
            "require_action": _truthy(row.get("require_action") or "是"),
            "management_hint": row.get("management_hint") or None,
            "source_ref": row.get("source_ref") or None,
            "effective_from": _parse_date(row.get("effective_from")),
            "effective_to": _parse_date(row.get("effective_to")),
        }
        if exists is None:
            session.add(SeverityPolicy(severity=severity, **fields))
            report.inserted += 1
        else:
            for field, value in fields.items():
                setattr(exists, field, value)
            report.updated += 1
    session.flush()
    return report


def import_hospital_constraints(path: str | Path, session: Session) -> ImportReport:
    """导入院内约束层（FR-DRUG-07）。"""
    report = ImportReport(source=str(path))
    for idx, raw in read_rows(path):
        report.total_rows += 1
        row = _row(raw, CONSTRAINT_ALIASES)
        kind = row.get("kind") or ""
        title = row.get("title") or ""
        problems = []
        if not kind:
            problems.append(RowIssue(idx, "error", "类型", "缺少约束类型", raw))
        if not title:
            problems.append(RowIssue(idx, "error", "标题", "缺少标题", raw))
        if not row.get("source_ref"):
            problems.append(RowIssue(idx, "error", "来源",
                                      "院内约束必须标注来源（FR-DRUG-07）", raw))
        if not row.get("version"):
            problems.append(RowIssue(idx, "error", "版本",
                                      "院内约束必须标注版本（FR-DRUG-07）", raw))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        exists = session.scalars(
            select(HospitalConstraint).where(
                HospitalConstraint.kind == kind,
                HospitalConstraint.title == title,
                HospitalConstraint.version == row.get("version"),
            )
        ).first()
        fields = {
            "content": row.get("content") or None,
            "scope": row.get("scope") or None,
            "source_ref": row.get("source_ref") or None,
            "region_code": row.get("region_code") or None,
            "effective_from": _parse_date(row.get("effective_from")),
            "effective_to": _parse_date(row.get("effective_to")),
        }
        if exists is None:
            session.add(HospitalConstraint(kind=kind, title=title,
                                           version=row.get("version") or None,
                                           **fields))
            report.inserted += 1
        else:
            for field, value in fields.items():
                setattr(exists, field, value)
            report.updated += 1
    session.flush()
    return report
