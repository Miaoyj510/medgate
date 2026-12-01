"""药品说明书与 DDI 图谱导入（增量 1.8 / 1.9；第 5 轮评审修订版）。

对应 PRD FR-DRUG-02：每条用药线索都要能指到说明书字段 + 版本 + 出处，
因此导入时把说明书拆成五个字段（禁忌 / 相互作用 / 剂量 / 适应症 / 黑框警告），
并保留版本与生效区间。

第 5 轮评审补上的导入口径（R5-B2 / R5-B3 / R5-S5）：

  · **剂型必填**：唯一键含剂型，与目录主键对齐。缺剂型的行不入库，
    否则同名同规格不同剂型（缓释片 vs 普通片）会整行互相覆盖。
  · **生效区间倒置 → error**：此前倒置行照常入库，问题只在判定端
    表现为"说明书缺失"，排查成本极高。
  · **缺每日最大剂量 / 剂量单位 → warning**：这类行入库，但该品种的
    剂量判定会全部未判定，必须让人看见。
  · **剂量单位归一 + 白名单**：写"毫克"的行要归一成 mg；认不出的单位
    报 warning（该品种剂量判定会不可比）。
  · **版本区间重叠 → warning**：同一品种同一规格两个版本区间重叠时，
    判定端无法确定该用哪一版，必须在导入期就暴露。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..catalog.importer import ImportReport, RowIssue, _parse_date, _parse_money, read_rows
from ..common.time import overlaps
from ..models import SEVERITIES, DdiLibrary, DdiRule, DdiScope, DrugLabel
from .units import normalize_unit

# 说明书表头 → 内部字段（走别名归一，R5-S5）
LABEL_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "generic_name": ("通用名", "通用名称", "药品名称", "药品通用名"),
    "dosage_form": ("剂型", "剂型名称", "制剂"),
    "spec": ("规格", "规格型号", "剂型规格"),
    "version": ("版本", "说明书版本", "说明书版本号"),
    "contraindication_text": ("禁忌", "禁忌症", "禁忌信息"),
    "allergen_keywords": ("过敏原关键词", "过敏原", "过敏关键词"),
    "interaction_text": ("相互作用", "药物相互作用", "相互作用信息"),
    "dosage_text": ("剂量说明", "用法用量", "剂量与用法"),
    "max_dose_per_day": ("每日最大剂量", "日最大剂量", "每日最大用量"),
    "dose_unit": ("剂量单位", "单位"),
    "max_dose_per_single": ("单次最大剂量", "一次最大剂量"),
    "max_duration_days": ("最长疗程天数", "疗程上限天数", "最长疗程"),
    "indication_text": ("适应症", "适应症信息", "适应症说明"),
    "indication_elements": ("适应症要素", "适应症要素名称"),
    "boxed_warning": ("黑框警告", "警示语", "黑框"),
    "effective_from": ("生效日期", "开始日期", "生效期起"),
    "effective_to": ("失效日期", "结束日期", "生效期止"),
    "source_ref": ("来源", "数据来源", "出处"),
}

# DDI 表头 → 内部字段
DDI_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "drug_a": ("药品A", "药品一", "药物A"),
    "drug_b": ("药品B", "药品二", "药物B"),
    "severity": ("严重程度", "严重级别", "危害等级"),
    "mechanism": ("机制描述", "机制", "相互作用机制"),
    "management": ("管理策略", "处理建议", "临床建议"),
    "library_version": ("库版本", "知识库版本", "DDI库版本"),
    "effective_from": ("生效日期", "开始日期"),
    "effective_to": ("失效日期", "结束日期"),
    "source_ref": ("来源", "数据来源", "出处"),
}

SCOPE_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "library_version": ("库版本", "知识库版本", "DDI库版本"),
    "generic_name": ("通用名", "通用名称", "药品名称"),
    "priority": ("优先级", "库优先级", "priority"),
    "effective_from": ("生效日期", "开始日期"),
    "effective_to": ("失效日期", "结束日期"),
    "source_ref": ("来源", "数据来源", "出处"),
}

_HEADER_LOOKUP: dict[str, str] = {}
for _internal, _aliases in (
    list(LABEL_FIELD_ALIASES.items())
    + list(DDI_FIELD_ALIASES.items())
    + list(SCOPE_FIELD_ALIASES.items())
):
    for _alias in _aliases:
        _HEADER_LOOKUP[_alias] = _internal


def _flat(raw: dict[str, Any]) -> dict[str, Any]:
    """表头归一到内部字段名（走别名表，R5-S5）。"""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key).strip()
        internal = _HEADER_LOOKUP.get(name)
        if internal is None:
            continue
        if value is None:
            out[internal] = ""
        elif isinstance(value, datetime):
            out[internal] = value.date().isoformat()
        elif isinstance(value, date):
            out[internal] = value.isoformat()
        else:
            out[internal] = str(value).strip()
    return out


def import_drug_labels(path: str | Path, session: Session) -> ImportReport:
    """导入药品说明书结构化字段。"""
    report = ImportReport(source=str(path))
    seen: set[tuple[str, str, str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        generic_name = row.get("generic_name") or ""
        dosage_form = row.get("dosage_form") or ""
        spec = row.get("spec") or ""
        version = row.get("version") or ""
        eff_from = _parse_date(row.get("effective_from"))
        eff_to = _parse_date(row.get("effective_to"))
        max_dose = _parse_money(row.get("max_dose_per_day")) if row.get("max_dose_per_day") else None
        max_single = (
            _parse_money(row.get("max_dose_per_single")) if row.get("max_dose_per_single") else None
        )
        duration_raw = row.get("max_duration_days") or ""
        max_duration = int(duration_raw) if str(duration_raw).isdigit() else None
        raw_unit = row.get("dose_unit") or ""
        unit = normalize_unit(raw_unit) if raw_unit else None

        problems: list[RowIssue] = []
        if not generic_name:
            problems.append(RowIssue(idx, "error", "通用名", "缺少通用名", raw_row))
        if not dosage_form:
            # R5-B3：剂型是必填维度，缺它会让同名同规格不同剂型互相覆盖
            problems.append(RowIssue(idx, "error", "剂型", "缺少剂型（唯一键含剂型，不得为空）", raw_row))
        if not spec:
            problems.append(RowIssue(idx, "error", "规格", "缺少规格", raw_row))
        if not version:
            problems.append(RowIssue(idx, "error", "版本", "缺少说明书版本", raw_row))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期", "生效日期无法解析", raw_row))
        if eff_to is None:
            problems.append(RowIssue(idx, "error", "失效日期", "失效日期无法解析", raw_row))
        if eff_from is not None and eff_to is not None and eff_from > eff_to:
            # R5-S5：区间倒置此前照常入库，只在判定端表现为"说明书缺失"
            problems.append(RowIssue(idx, "error", "生效日期",
                                      f"生效日期 {eff_from} 晚于失效日期 {eff_to}，区间倒置", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        key = (generic_name, dosage_form, spec, version)
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"说明书（{generic_name}/{dosage_form}/{spec}/{version}）"
                                          "在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(key)

        # 缺最大剂量 / 单位 → warning：入库但该品种剂量判定会全部未判定
        if max_dose is None:
            report.issues.append(RowIssue(idx, "warning", "每日最大剂量",
                                          "未登记每日最大剂量，该品种剂量判定将全部未判定", raw_row))
        if not raw_unit:
            report.issues.append(RowIssue(idx, "warning", "剂量单位",
                                          "未登记剂量单位，该品种剂量判定将全部未判定", raw_row))
        elif unit is None:
            report.issues.append(RowIssue(idx, "warning", "剂量单位",
                                          f"剂量单位「{raw_unit}」无法归一，剂量比较不可比", raw_row))

        # 同品种其他版本的区间重叠 → warning（R5-B2：判定端会取到不该取的那版）
        others = session.scalars(
            select(DrugLabel).where(
                DrugLabel.generic_name == generic_name,
                DrugLabel.dosage_form == dosage_form,
                DrugLabel.spec == spec,
                DrugLabel.version != version,
            )
        ).all()
        for other in others:
            if overlaps(eff_from, eff_to, other.effective_from, other.effective_to):
                report.issues.append(RowIssue(idx, "warning", "版本",
                                              f"与版本 {other.version} 的生效区间重叠，"
                                              "同日将无法确定适用版本", raw_row))
                break

        exists = session.scalars(
            select(DrugLabel).where(
                DrugLabel.generic_name == generic_name,
                DrugLabel.dosage_form == dosage_form,
                DrugLabel.spec == spec,
                DrugLabel.version == version,
            )
        ).first()
        fields = {
            "contraindication_text": row.get("contraindication_text") or None,
            "allergen_keywords": row.get("allergen_keywords") or None,
            "interaction_text": row.get("interaction_text") or None,
            "dosage_text": row.get("dosage_text") or None,
            "max_dose_per_day": max_dose,
            "dose_unit": unit,
            "max_dose_per_single": max_single,
            "max_duration_days": max_duration,
            "indication_text": row.get("indication_text") or None,
            "indication_elements": row.get("indication_elements") or None,
            "boxed_warning": row.get("boxed_warning") or None,
            "effective_from": eff_from,
            "effective_to": eff_to,
            "source_ref": row.get("source_ref") or None,
        }
        if exists is None:
            session.add(DrugLabel(
                generic_name=generic_name, dosage_form=dosage_form,
                spec=spec, version=version, **fields,
            ))
            report.inserted += 1
        else:
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            report.updated += 1
    session.flush()
    return report


def import_ddi_rules(path: str | Path, session: Session) -> ImportReport:
    """导入 DDI 药品对规则（增量 1.9）。

    严重程度必须落在受控分级里（FR-DRUG-05）；药品对按名称排序存，
    查询时两侧都可命中。
    """
    report = ImportReport(source=str(path))
    seen: set[tuple[str, str, str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        drug_a = row.get("drug_a") or ""
        drug_b = row.get("drug_b") or ""
        severity = row.get("severity") or ""
        library_version = row.get("library_version") or ""
        eff_from = _parse_date(row.get("effective_from"))
        eff_to = _parse_date(row.get("effective_to"))

        problems: list[RowIssue] = []
        if not drug_a:
            problems.append(RowIssue(idx, "error", "药品A", "缺少药品A", raw_row))
        if not drug_b:
            problems.append(RowIssue(idx, "error", "药品B", "缺少药品B", raw_row))
        if drug_a and drug_b and drug_a == drug_b:
            problems.append(RowIssue(idx, "error", "药品B", "药品A 与药品B 相同", raw_row))
        if severity not in SEVERITIES:
            problems.append(RowIssue(idx, "error", "严重程度",
                                      f"严重程度「{severity}」不在受控分级 {SEVERITIES} 内", raw_row))
        if not library_version:
            problems.append(RowIssue(idx, "error", "库版本", "缺少库版本", raw_row))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期", "生效日期无法解析", raw_row))
        if eff_to is None:
            problems.append(RowIssue(idx, "error", "失效日期", "失效日期无法解析", raw_row))
        if eff_from is not None and eff_to is not None and eff_from > eff_to:
            problems.append(RowIssue(idx, "error", "生效日期",
                                      f"生效日期 {eff_from} 晚于失效日期 {eff_to}，区间倒置", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        pair = tuple(sorted([drug_a, drug_b]))
        key = (pair[0], pair[1], library_version, eff_from.isoformat())
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"药品对（{pair[0]}/{pair[1]}）在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(key)

        others = session.scalars(
            select(DdiRule).where(
                DdiRule.drug_a == pair[0],
                DdiRule.drug_b == pair[1],
                DdiRule.library_version == library_version,
                DdiRule.effective_from != eff_from,
            )
        ).all()
        for other in others:
            if overlaps(eff_from, eff_to, other.effective_from, other.effective_to):
                report.issues.append(RowIssue(idx, "warning", "库版本",
                                              "与同库版本区间重叠，判定端将无法确定适用规则", raw_row))
                break

        exists = session.scalars(
            select(DdiRule).where(
                DdiRule.drug_a == pair[0],
                DdiRule.drug_b == pair[1],
                DdiRule.library_version == library_version,
                DdiRule.effective_from == eff_from,
            )
        ).first()
        fields = {
            "severity": severity,
            "mechanism": row.get("mechanism") or None,
            "management": row.get("management") or None,
            "effective_to": eff_to,
            "source_ref": row.get("source_ref") or None,
        }
        if exists is None:
            session.add(DdiRule(
                drug_a=pair[0], drug_b=pair[1], library_version=library_version,
                effective_from=eff_from, **fields,
            ))
            report.inserted += 1
        else:
            # 覆盖必须留痕：依据原文被清空 = 依据丢失（R6-B6④）
            if exists.mechanism and not fields["mechanism"]:
                report.issues.append(RowIssue(
                    idx, "warning", "机制描述",
                    "本次导入未提供机制描述，原有依据原文将被清空（依据丢失）", raw_row))
            if exists.severity != fields["severity"]:
                report.issues.append(RowIssue(
                    idx, "warning", "严重程度",
                    f"严重程度由「{exists.severity}」改为「{fields['severity']}」", raw_row))
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            report.updated += 1
    session.flush()
    return report


def import_ddi_libraries(path: str | Path, session: Session) -> ImportReport:
    """导入 DDI 库版本元信息（优先级、来源、生效区间）。

    多库并存是常态（院内库 + 国家级库）。没有优先级声明，判定端只能
    按库名字典序静默择一（R6-B2）——所以优先级是**数据侧必须给的**。
    """
    report = ImportReport(source=str(path))
    seen: set[str] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        library_version = row.get("library_version") or ""
        priority_raw = row.get("priority") or ""
        eff_from = _parse_date(row.get("effective_from"))
        eff_to = _parse_date(row.get("effective_to"))

        problems: list[RowIssue] = []
        if not library_version:
            problems.append(RowIssue(idx, "error", "库版本", "缺少库版本", raw_row))
        priority = None
        if priority_raw:
            try:
                priority = int(priority_raw)
            except ValueError:
                problems.append(RowIssue(idx, "error", "优先级",
                                          f"优先级「{priority_raw}」不是整数", raw_row))
        if eff_from is not None and eff_to is not None and eff_from > eff_to:
            problems.append(RowIssue(idx, "error", "生效日期",
                                      f"生效日期 {eff_from} 晚于失效日期 {eff_to}，区间倒置", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        if library_version in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"库版本「{library_version}」在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(library_version)

        exists = session.scalars(
            select(DdiLibrary).where(DdiLibrary.library_version == library_version)
        ).first()
        fields = {
            "priority": priority if priority is not None else 100,
            "effective_from": eff_from,
            "effective_to": eff_to,
            "source_ref": row.get("source_ref") or None,
        }
        if exists is None:
            session.add(DdiLibrary(library_version=library_version, **fields))
            report.inserted += 1
        else:
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            report.updated += 1
    session.flush()
    return report


def import_ddi_scope(path: str | Path, session: Session) -> ImportReport:
    """导入 DDI 库的覆盖范围（哪些通用名在库内），带生效区间。

    R6-B3：这张表不能是一张"声称表"。导入时按 (库版本, 通用名) 反查该库
    的规则，为 0 条则报 warning——否则只要把药名抄进覆盖表，未导规则的部分
    就会集体变成"已核、无已知相互作用"，这张表想防的问题从它本身回来了。
    """
    report = ImportReport(source=str(path))
    seen: set[tuple[str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        library_version = row.get("library_version") or ""
        generic_name = row.get("generic_name") or ""
        eff_from = _parse_date(row.get("effective_from"))
        eff_to = _parse_date(row.get("effective_to"))
        problems: list[RowIssue] = []
        if not library_version:
            problems.append(RowIssue(idx, "error", "库版本", "缺少库版本", raw_row))
        if not generic_name:
            problems.append(RowIssue(idx, "error", "通用名", "缺少通用名", raw_row))
        if eff_from is not None and eff_to is not None and eff_from > eff_to:
            problems.append(RowIssue(idx, "error", "生效日期",
                                      f"生效日期 {eff_from} 晚于失效日期 {eff_to}，区间倒置", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        key = (library_version, generic_name)
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"（{library_version}/{generic_name}）在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(key)

        # 声称覆盖但该库该药一条规则都没有 → warning（R6-B3）
        rule_count = session.scalar(
            select(func.count()).select_from(DdiRule).where(
                (DdiRule.library_version == library_version)
                & ((DdiRule.drug_a == generic_name) | (DdiRule.drug_b == generic_name))
            )
        ) or 0
        if rule_count == 0:
            report.issues.append(RowIssue(
                idx, "warning", "通用名",
                f"声称覆盖「{generic_name}」，但库 {library_version} 中没有该药的任何规则", raw_row))

        exists = session.scalars(
            select(DdiScope).where(
                DdiScope.library_version == library_version,
                DdiScope.generic_name == generic_name,
            )
        ).first()
        fields = {
            "effective_from": eff_from,
            "effective_to": eff_to,
            "source_ref": row.get("source_ref") or None,
        }
        if exists is None:
            session.add(DdiScope(
                library_version=library_version, generic_name=generic_name, **fields,
            ))
            report.inserted += 1
        else:
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            report.updated += 1
    session.flush()
    return report
