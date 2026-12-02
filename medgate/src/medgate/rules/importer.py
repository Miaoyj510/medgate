"""规则批次与候选规则导入（增量 1.13，S1/S2）。

对应 PRD 9.5 的 S1 批次登记、S2 结构解析。导入的是**两库公开批次的结构化附件**
（批次号、规则名、审核逻辑、逻辑依据、知识点明细、对应医保编码）。

导入只做**登记与解析**，分类 / 边界 / 绑定在导入后由 `pipeline` 跑（S3~S6）。
凡解析不出来的行都进异常报告，不静默丢弃。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.importer import ImportReport, RowIssue, _parse_date, read_rows
from ..models import RuleBatch, RuleCandidate
from .pipeline import (
    classify_and_bind,
    formalize,
    generate_samples,
    parse_conditions,
    selfcheck_samples,
)

BATCH_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "batch_no": ("批次号", "批次编号", "batch_no"),
    "publish_batch": ("发布批次", "publish_batch"),
    "pharmacology_class": ("药理类别", "分类", "pharmacology_class"),
    "publisher": ("发布方", "publisher"),
    "source_ref": ("来源", "数据来源", "出处"),
    "registered_by": ("登记人", "registered_by"),
}

CANDIDATE_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "batch_no": ("批次号", "批次编号"),
    "rule_code": ("规则号", "规则编号", "rule_code"),
    "rule_name": ("规则名", "规则名称"),
    "source_clause_text": ("原条款文本", "条款原文", "原条款"),
    "logic_text": ("审核逻辑", "审核逻辑说明"),
    "rationale": ("逻辑依据", "依据"),
    "knowledge_points": ("知识点", "知识点明细"),
    "code_anchors": ("对应编码", "对应医保编码"),
    "variable": ("变量", "判定变量"),
    "op": ("算子", "判定算子"),
    "value": ("取值域", "取值"),
    "rule_family": ("规则族", "rule_family"),
    "namespace": ("命名空间", "namespace"),
    "region_code": ("属地", "统筹区"),
    "priority": ("优先级", "priority"),
    "effective_from": ("生效日期", "启用日期", "effective_from"),
    "converted_by": ("转换人", "converted_by"),
    "source_ref": ("来源", "数据来源", "出处"),
}

_HEADER_LOOKUP: dict[str, str] = {}
for _internal, _aliases in (
    list(BATCH_FIELD_ALIASES.items()) + list(CANDIDATE_FIELD_ALIASES.items())
):
    for _alias in _aliases:
        _HEADER_LOOKUP[_alias] = _internal


def _flat(raw: dict[str, Any]) -> dict[str, Any]:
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


def import_rule_batches(path: str | Path, session: Session) -> ImportReport:
    """S1：批次登记。"""
    report = ImportReport(source=str(path))
    seen: set[str] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        batch_no = row.get("batch_no") or ""
        problems: list[RowIssue] = []
        if not batch_no:
            problems.append(RowIssue(idx, "error", "批次号", "缺少批次号", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        if batch_no in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"批次号「{batch_no}」在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(batch_no)
        exists = session.scalars(
            select(RuleBatch).where(RuleBatch.batch_no == batch_no)
        ).first()
        fields = {
            "publish_batch": row.get("publish_batch") or None,
            "pharmacology_class": row.get("pharmacology_class") or None,
            "publisher": row.get("publisher") or None,
            "source_ref": row.get("source_ref") or None,
            "registered_by": row.get("registered_by") or None,
            "registered_at": datetime.now(),
        }
        if exists is None:
            session.add(RuleBatch(batch_no=batch_no, **fields))
            report.inserted += 1
        else:
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            report.updated += 1
    session.flush()
    return report


def import_rule_candidates(path: str | Path, session: Session) -> ImportReport:
    """S2：结构解析 → 候选规则，并立即跑 S3~S6（分类 / 边界 / 绑定）。"""
    report = ImportReport(source=str(path))
    seen: set[tuple[str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row = _flat(raw_row)
        batch_no = row.get("batch_no") or ""
        rule_code = row.get("rule_code") or ""
        problems: list[RowIssue] = []
        if not batch_no:
            problems.append(RowIssue(idx, "error", "批次号", "缺少批次号", raw_row))
        if not rule_code:
            problems.append(RowIssue(idx, "error", "规则号", "缺少规则号", raw_row))
        if not row.get("rule_name"):
            problems.append(RowIssue(idx, "error", "规则名", "缺少规则名", raw_row))
        if not row.get("source_clause_text"):
            # FR-RULE-02：原条款文本必留，缺了不得入库
            problems.append(RowIssue(idx, "error", "原条款文本", "缺少原条款文本（FR-RULE-02）", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue

        key = (batch_no, rule_code)
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"规则（{batch_no}/{rule_code}）在本文件内重复", raw_row))
            report.invalid += 1
            continue
        seen.add(key)

        priority_raw = row.get("priority") or ""
        try:
            priority = int(priority_raw) if priority_raw else 10
        except ValueError:
            report.issues.append(RowIssue(idx, "warning", "优先级",
                                          f"优先级「{priority_raw}」不是整数，按 10 处理", raw_row))
            priority = 10

        exists = session.scalars(
            select(RuleCandidate).where(
                RuleCandidate.batch_no == batch_no,
                RuleCandidate.rule_code == rule_code,
            )
        ).first()
        fields = {
            "rule_name": row.get("rule_name") or "",
            "source_clause_text": row.get("source_clause_text") or None,
            "logic_text": row.get("logic_text") or None,
            "rationale": row.get("rationale") or None,
            "knowledge_points": row.get("knowledge_points") or None,
            "code_anchors": row.get("code_anchors") or None,
            "rule_family": row.get("rule_family") or None,
            "namespace": row.get("namespace") or None,
            "region_code": row.get("region_code") or None,
            "priority": priority,
            "effective_from": _parse_date(row.get("effective_from") or ""),
            "converted_by": row.get("converted_by") or None,
            "source_ref": row.get("source_ref") or None,
        }
        if exists is None:
            candidate = RuleCandidate(batch_no=batch_no, rule_code=rule_code, **fields)
            session.add(candidate)
            report.inserted += 1
        else:
            for field_name, value in fields.items():
                setattr(exists, field_name, value)
            candidate = exists
            report.updated += 1

        # S5 条件形式化 + S3~S6 分类 / 边界 / 绑定
        variable = row.get("variable") or ""
        op = row.get("op") or ""
        dsl, reason = parse_conditions(variable=variable, op=op, raw_value=row.get("value"))
        if dsl is None:
            report.undetermined += 1
            report.issues.append(RowIssue(idx, "warning", "算子",
                                          f"不可形式化：{reason}", raw_row))
        else:
            formalize(candidate, variable=variable, op=op, raw_value=row.get("value"))
        result = classify_and_bind(candidate)
        if result["needs_human"]:
            report.issues.append(RowIssue(
                idx, "warning", "人工复核",
                f"分类={result['classification']}、边界项={result['boundary_flag']}、"
                f"绑定={'成功' if result['binding']['bound'] else '失败'}，必审", raw_row))
        # S7 样例生成与抽检（R8-B5：此前 generate_samples 全仓无调用点，
        # "样例生成"这一步只存在于文档里）
        samples = generate_samples(candidate)
        report.sampled += len(samples)
        for problem in selfcheck_samples(candidate):
            report.issues.append(RowIssue(idx, "warning", "样例自检",
                                          problem["issue"], raw_row))

    session.flush()
    return report
