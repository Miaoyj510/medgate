"""费用明细的编码有效性核查（增量 1.5）。

对应 PRD FR-COST-04（线索分类）、FR-COST-05（覆盖率说明）、9.7（四套编码映射）。

三条硬纪律：
  · **编码类结论只出"不符 / 待映射 / 要素缺失"，不出支付结论**——支付范围与限价
    由 1.6 / 1.7 负责，编码核查不越界；
  · **映射不唯一不自动择一**：同一院内码对应多个医保码且无主用标记时，判为未确定，
    计入未判定并进映射待办池；
  · **未判定必须显式**：编码不在库、映射缺失、要素缺失一律输出原因与覆盖率影响，
    不静默放过（FR-COST-05）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.query import PURPOSE_CLASS, query_catalog
from ..catalog.version import VersionKey, assert_resolved
from ..models import MAPPING_DRUG, CodeMapping, CodeMappingLink

# 类别与规则编号统一从 medgate.codes 取（R5-S6：此前这里与 price.py 各定义一份，
# 值相同、两处定义，接 1.13 台账时仍要扫五个文件）
from ..codes import (
    CODE_INVALID,
    INFO_MISSING,
    RULE_CODE,
    RULE_INFO,
)

CATEGORY_CODE_INVALID = CODE_INVALID
CATEGORY_INFO_MISSING = INFO_MISSING

RULE_CODE_INVALID = RULE_CODE
RULE_CODE_MISSING = RULE_INFO


@dataclass(frozen=True)
class CodingClue:
    """编码类线索。"""

    category: str
    rule_code: str
    quote: str
    source_ref: str
    version_triple: str
    confidence: float
    undetermined_reason: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "rule_code": self.rule_code,
            "quote": self.quote,
            "source_ref": self.source_ref,
            "version_triple": self.version_triple,
            "confidence": self.confidence,
            "undetermined_reason": self.undetermined_reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class FeeLineReview:
    """单条费用明细的核查结果。"""

    line_ref: str
    name: str
    local_code: str | None = None
    mapped_code: str | None = None
    covered: bool = False
    clues: tuple[CodingClue, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_ref": self.line_ref,
            "name": self.name,
            "local_code": self.local_code,
            "mapped_code": self.mapped_code,
            "covered": self.covered,
            "clues": [c.to_dict() for c in self.clues],
        }


@dataclass(frozen=True)
class FeeReviewResult:
    """费用侧编码核查的整体结果，含覆盖率与映射待办池。"""

    lines: tuple[FeeLineReview, ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    mapping_backlog: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "lines": [line.to_dict() for line in self.lines],
            "coverage": self.coverage,
            "mapping_backlog": list(self.mapping_backlog),
        }


def _valid_at(day: date, start: date | None, end: date | None) -> bool:
    if start is not None and day < start:
        return False
    if end is not None and day > end:
        return False
    return True


def _lookup_code(
    session: Session, code: str, code_system: str | None, day: date
) -> tuple[CodeMapping | None, list[str]]:
    """查编码库条目，返回 (条目, 命中的编码体系列表)。

    跨体系同码时**不能随便取一条**（R3-B4）：返回全部命中体系，由调用方判歧义。
    """
    stmt = select(CodeMapping).where(CodeMapping.code == code)
    if code_system:
        stmt = stmt.where(CodeMapping.code_system == code_system)
    rows = list(session.scalars(stmt).all())
    valid = [r for r in rows if _valid_at(day, r.effective_from, r.effective_to)]
    systems = sorted({r.code_system for r in valid})
    if not valid:
        return None, systems
    return valid[0], systems


def _lookup_links(
    session: Session, mapping_type: str, local_code: str, day: date
) -> list[CodeMappingLink]:
    rows = session.scalars(
        select(CodeMappingLink).where(
            CodeMappingLink.mapping_type == mapping_type,
            CodeMappingLink.local_code == local_code,
        )
    ).all()
    return [r for r in rows if _valid_at(day, r.effective_from, r.effective_to)]


def review_fee_lines(
    session: Session,
    lines: list[dict[str, Any]],
    version_key: VersionKey,
    *,
    mapping_type: str = MAPPING_DRUG,
) -> FeeReviewResult:
    """对费用明细逐条做编码有效性核查。

    每条明细输出：是否覆盖（covered）、编码类线索、映射到的医保码；
    整体输出覆盖率（覆盖/未判定/原因分布）与映射待办池。
    """
    # 版本未唯一解析时直接阻断：否则同一把坏钥匙会因"有没有编码"走出两种行为（R3-B5）
    assert_resolved(version_key)
    day = version_key.service_date
    reviews: list[FeeLineReview] = []
    backlog: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    covered = 0

    for index, line in enumerate(lines, start=1):
        name = (line.get("name") or "").strip()
        local_code = (line.get("local_code") or "").strip() or None
        given_code = (line.get("code") or "").strip() or None
        given_system = (line.get("code_system") or "").strip() or None
        line_ref = str(line.get("line_ref") or f"L{index}")
        clues: list[CodingClue] = []
        triple = version_key.version_triple
        mapped_code: str | None = None
        undetermined: str | None = None

        # 1) 医保码来源：直接给出 > 院内码映射
        link_system: str | None = None
        if given_code and not given_system:
            # 明细自带编码但没带体系：跨体系同码时无法判定属于哪套标准 → 不猜（R3-B4）
            _, hit_systems = _lookup_code(session, given_code, None, day)
            ambiguous = len(hit_systems) > 1
            if ambiguous:
                undetermined = (f"医保编码 {given_code} 同时存在于 "
                                f"{'、'.join(hit_systems)}，编码体系归属不唯一")
                reason_text = "编码体系歧义"
                hint = "确认该编码属于哪个编码体系，并在明细中标注"
            else:
                undetermined = "缺少编码体系，无法判断该编码属于哪套编码标准"
                reason_text = "缺少编码体系"
                hint = "在费用明细中补录编码体系（药品分类与代码 / 医用耗材 / ICD-10 …）"
            clues.append(CodingClue(
                category=CATEGORY_INFO_MISSING, rule_code=RULE_CODE_MISSING,
                quote=f"医保编码 {given_code} 未标注编码体系"
                      + (f"（同时命中 {'、'.join(hit_systems)}）" if ambiguous else ""),
                source_ref="费用明细要素",
                version_triple=triple, confidence=0.95,
                undetermined_reason=undetermined,
                detail={"code": given_code, "name": name, "systems": hit_systems},
            ))
            backlog.append({"line_ref": line_ref, "local_code": local_code,
                            "name": name, "reason": reason_text, "hint": hint})
            given_code = None
        if given_code:
            mapped_code = given_code
        elif local_code:
            links = _lookup_links(session, mapping_type, local_code, day)
            if not links:
                undetermined = f"院内码 {local_code} 在生效期内没有医保编码映射"
                clues.append(CodingClue(
                    category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                    quote=f"院内码 {local_code} 未找到生效的医保编码映射",
                    source_ref="code_mapping_link（映射表）",
                    version_triple=triple, confidence=0.95,
                    undetermined_reason=undetermined,
                    detail={"local_code": local_code, "name": name},
                ))
                backlog.append({"line_ref": line_ref, "local_code": local_code,
                                "name": name, "reason": "映射缺失",
                                "hint": "在编码映射表补录院内码 → 医保码映射并指定生效区间"})
            else:
                primary = [link for link in links if link.is_primary]
                if len(primary) == 1:
                    mapped_code = primary[0].code
                    link_system = primary[0].code_system
                elif len(primary) > 1:
                    undetermined = f"院内码 {local_code} 存在多个主用映射，未唯一确定"
                    clues.append(CodingClue(
                        category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                        quote=f"院内码 {local_code} 存在 {len(primary)} 个主用映射",
                        source_ref="code_mapping_link（映射表）",
                        version_triple=triple, confidence=0.8,
                        undetermined_reason=undetermined,
                        detail={"local_code": local_code, "candidates": [item.code for item in primary]},
                    ))
                    backlog.append({"line_ref": line_ref, "local_code": local_code,
                                    "name": name, "reason": "主用映射不唯一",
                                    "hint": "为该院内码保留唯一主用映射，其余置为非主用"})
                else:
                    undetermined = f"院内码 {local_code} 映射到多个医保编码且无主用标记，未唯一确定"
                    clues.append(CodingClue(
                        category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                        quote=f"院内码 {local_code} 映射到 {len(links)} 个医保编码且无主用标记",
                        source_ref="code_mapping_link（映射表）",
                        version_triple=triple, confidence=0.8,
                        undetermined_reason=undetermined,
                        detail={"local_code": local_code, "candidates": [item.code for item in links]},
                    ))
                    backlog.append({"line_ref": line_ref, "local_code": local_code,
                                    "name": name, "reason": "映射不唯一",
                                    "hint": "为主用医保码打上主用标记"})
        else:
            undetermined = "缺少院内码与医保编码，要素缺失"
            clues.append(CodingClue(
                category=CATEGORY_INFO_MISSING, rule_code=RULE_CODE_MISSING,
                quote="该费用条目既无院内码也无医保编码，无法完成编码有效性核对",
                source_ref="费用明细要素",
                version_triple=triple, confidence=0.95,
                undetermined_reason=undetermined,
                detail={"name": name},
            ))
            backlog.append({"line_ref": line_ref, "local_code": None,
                            "name": name, "reason": "要素缺失",
                            "hint": "补录院内码或医保编码后重新提交"})

        # 2) 医保码在编码库中是否有效（编码库月度更新，按就诊日期判定）
        if mapped_code:
            entry, hit_systems = _lookup_code(session, mapped_code, link_system, day)
            if len(hit_systems) > 1:
                undetermined = undetermined or (
                    f"医保编码 {mapped_code} 在多个编码体系中同时命中，归属不唯一"
                )
                clues.append(CodingClue(
                    category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                    quote=f"医保编码 {mapped_code} 同时存在于 {'、'.join(hit_systems)}，归属不唯一",
                    source_ref="code_mapping（编码库）",
                    version_triple=triple, confidence=0.85,
                    undetermined_reason=undetermined,
                    detail={"code": mapped_code, "systems": hit_systems},
                ))
                backlog.append({"line_ref": line_ref, "local_code": local_code,
                                "name": name, "reason": "编码体系歧义",
                                "hint": "确认该编码属于哪个编码体系，或在明细中标注体系"})
                mapped_code = None
                entry = None
            elif entry is None:
                undetermined = undetermined or f"医保编码 {mapped_code} 在编码库中无生效版本"
                clues.append(CodingClue(
                    category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                    quote=f"医保编码 {mapped_code} 在编码库中不存在或不在生效期内",
                    source_ref="code_mapping（编码库）",
                    version_triple=triple, confidence=0.95,
                    undetermined_reason=undetermined,
                    detail={"code": mapped_code, "service_date": day.isoformat()},
                ))
                backlog.append({"line_ref": line_ref, "local_code": local_code,
                                "name": name, "reason": "医保编码不在生效期内",
                                "hint": "核对编码库月度版本与该编码的生效区间"})
                mapped_code = None
            else:
                # 3) 编码与名称一致性：编码库里的名称与明细名称对不上 → 编码不符
                if name:
                    code_row, _ = _lookup_code(session, mapped_code, link_system, day)
                    if code_row is not None and code_row.name and code_row.name != name:
                        clues.append(CodingClue(
                            category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                            quote=f"编码与名称不一致：编码 {mapped_code} 在编码库中对应「{code_row.name}」，明细名称为「{name}」",
                            source_ref="code_mapping（编码库）",
                            version_triple=triple, confidence=0.9,
                            undetermined_reason="编码与药品名称不一致，需人工确认",
                            detail={"code": mapped_code, "code_name": code_row.name, "line_name": name},
                        ))
                        undetermined = undetermined or "编码与药品名称不一致，需人工确认"

                # 4) 甲乙类一致性：编码库标识 vs 目录条目标识
                cat = query_catalog(session, name=name, purpose=PURPOSE_CLASS,
                                    version_key=version_key)
                if cat.entries:
                    dir_class = cat.entries[0].entry.class_flag
                    if entry.class_flag and dir_class and entry.class_flag != dir_class:
                        clues.append(CodingClue(
                            category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                            quote=f"甲乙类不一致：编码库标记「{entry.class_flag}」，目录条目标记「{dir_class}」",
                            source_ref="code_mapping / drug_catalog",
                            version_triple=triple, confidence=0.9,
                            detail={"code": mapped_code, "code_class": entry.class_flag,
                                    "catalog_class": dir_class},
                        ))
                        undetermined = undetermined or "甲乙类标识不一致，需人工确认"

        is_covered = mapped_code is not None and not undetermined
        if is_covered:
            covered += 1
        else:
            key = undetermined or "其他未判定"
            reasons[key] = reasons.get(key, 0) + 1

        reviews.append(FeeLineReview(
            line_ref=line_ref, name=name, local_code=local_code, mapped_code=mapped_code,
            covered=is_covered, clues=tuple(clues),
        ))

    total = len(lines)
    coverage = {
        "covered_lines": covered,
        "total_lines": total,
        "undetermined_lines": total - covered,
        "reasons": reasons,
    }
    return FeeReviewResult(
        lines=tuple(reviews),
        coverage=coverage,
        mapping_backlog=tuple(backlog),
    )
