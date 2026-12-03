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
from ..codes import PRICE_ITEM_MISALIGNED, RULE_PRICE_ITEM
from ..models import (
    MAPPING_CONSUMABLE,
    MAPPING_DRUG,
    CodeMapping,
    CodeMappingLink,
    ServiceItemMapping,
)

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
    price_item_alignment: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_ref": self.line_ref,
            "name": self.name,
            "local_code": self.local_code,
            "mapped_code": self.mapped_code,
            "covered": self.covered,
            "clues": [c.to_dict() for c in self.clues],
            "price_item_alignment": self.price_item_alignment,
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


def code_system_of(session: Session, code: str, day: date) -> str | None:
    """某个医保码属于哪个编码体系（费用侧按体系分流判定用）。

    服务项目与耗材**不适用**药品目录与药品限价；把它们当药品去查目录，
    每一行都会误报"目录不符"（第 1.16 轮联调发现）。

    **同码跨体系时返回 None**（R11-S-23'）：此前直接取 `valid[0]` ——
    没有 ORDER BY 时读数取决于库返回顺序，同一份数据可能两次跑出两个结论
    （9999 元的药品按耗材免检，或者出限价不符）。体系不唯一就是**不唯一**，
    交由闸门判"体系不可识别 → 未判定"。
    """
    entry, systems = _lookup_code(session, code, None, day)
    if len(systems) > 1:
        return None
    if entry is not None:
        return entry.code_system
    return systems[0] if systems else None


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




PRICE_ITEM_SYSTEM = "医疗服务项目"


def _price_item_alignment(session: Session, code: str, day: date) -> dict[str, Any] | None:
    """价格项目的新旧版本对齐（FR-COST-08）。

    立项指南附「新项目 ↔ 旧项目」映射表，明细里仍写旧项目号时要能说明
    它对应哪个新项目；旧项目已停用而新项目尚未在编码库生效时，明细不可判定。
    """
    from ..models import PriceItemMapping

    rows = session.scalars(
        select(PriceItemMapping).where(PriceItemMapping.old_code == code)
        .order_by(PriceItemMapping.id)
    ).all()
    valid = [
        r for r in rows
        if (r.effective_from is None or r.effective_from <= day)
        and (r.effective_to is None or r.effective_to >= day)
    ]
    if not valid:
        return None
    if len(valid) > 1:
        # 一对多：新旧项目映射不唯一。
        # 此前 `mapping = valid[-1]` 静默取末条 —— 把"版本不确定"读成"版本确定"，
        # 方向是**放行**（R10-B10）。
        return {
            "old_code": code,
            "new_code": None,
            "old_name": None,
            "new_name": None,
            "guide_batch": None,
            "new_code_active": False,
            "ambiguous": True,
            "candidates": [
                {
                    "old_code": r.old_code,
                    "new_code": r.new_code,
                    "guide_batch": r.guide_batch,
                    "source_ref": r.source_ref,
                }
                for r in valid
            ],
            "source_ref": None,
        }
    mapping = valid[0]
    new_entry, _systems = _lookup_code(session, mapping.new_code, PRICE_ITEM_SYSTEM, day)
    return {
        "old_code": mapping.old_code,
        "new_code": mapping.new_code,
        "old_name": mapping.old_name,
        "new_name": mapping.new_name,
        "guide_batch": mapping.guide_batch,
        "new_code_active": new_entry is not None,
        "ambiguous": False,
        "candidates": [],
        "source_ref": mapping.source_ref,
    }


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
        price_item_alignment: dict[str, Any] | None = None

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
                elif len(links) == 1:
                    # 只有一条生效候选：主用标记留空不影响唯一性，仍可判定。
                    # （"留空=未声明主用"要靠这一支才不会把单条映射打成未判定，
                    #   否则所有没写「主用映射」列的映射表都会变成未判定。）
                    mapped_code = links[0].code
                    link_system = links[0].code_system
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

                # 3.5) 价格项目版本对齐（FR-COST-08）
                if entry is not None and entry.code_system == PRICE_ITEM_SYSTEM:
                    alignment = _price_item_alignment(session, mapped_code, day)
                    if alignment is not None:
                        if alignment.get("ambiguous"):
                            undetermined = undetermined or (
                                f"价格项目 {alignment['old_code']} 在立项指南中对应 "
                                f"{len(alignment.get('candidates') or [])} 个新项目，"
                                "新旧项目映射不唯一，无法唯一确定版本"
                            )
                            clues.append(CodingClue(
                                category=PRICE_ITEM_MISALIGNED,
                                rule_code=RULE_PRICE_ITEM,
                                quote=(f"旧项目 {alignment['old_code']} 对应 "
                                       f"{len(alignment.get('candidates') or [])} 个新项目，"
                                       "新旧项目映射不唯一"),
                                source_ref="price_item_mapping（立项指南新旧项目映射）",
                                version_triple=triple, confidence=0.8,
                                undetermined_reason=undetermined,
                                detail=alignment,
                            ))
                            backlog.append({
                                "line_ref": line_ref, "local_code": local_code,
                                "name": name, "reason": "价格项目新旧映射不唯一",
                                "hint": "同一旧项目号只保留一条生效的新项目对应关系",
                            })
                        elif not alignment["new_code_active"]:
                            undetermined = undetermined or (
                                f"价格项目 {alignment['old_code']} 已按立项指南"
                                f"（批次 {alignment['guide_batch'] or '未标注'}）换版为 "
                                f"{alignment['new_code']}，但新项目在编码库中尚无生效版本，"
                                "明细需补件对齐"
                            )
                            clues.append(CodingClue(
                                category=PRICE_ITEM_MISALIGNED,
                                rule_code=RULE_PRICE_ITEM,
                                quote=(f"旧项目 {alignment['old_code']}"
                                       f"（{alignment['old_name'] or '未标注'}）对应新项目 "
                                       f"{alignment['new_code']}"
                                       f"（{alignment['new_name'] or '未标注'}）"),
                                source_ref=alignment["source_ref"]
                                or "price_item_mapping（立项指南新旧项目映射）",
                                version_triple=triple, confidence=0.85,
                                undetermined_reason=undetermined,
                                detail=alignment,
                            ))
                            backlog.append({
                                "line_ref": line_ref, "local_code": local_code,
                                "name": name, "reason": "价格项目版本不对齐",
                                "hint": "按立项指南换版补录新项目编码后重新提交",
                            })
                        else:
                            price_item_alignment = alignment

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
            price_item_alignment=price_item_alignment,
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

SERVICE_ITEM_TYPE = "service_item"
CONSUMABLE_TYPE = "consumable"


def review_service_items(
    session: Session,
    lines: list[dict[str, Any]],
    version_key: VersionKey,
) -> FeeReviewResult:
    """**医疗服务项目**明细的编码核查（FR-CAT-03 / FR-COST-08）。

    服务项目不在药品目录里，走的是 M4「院内收费项目 ↔ 医疗服务项目编码」映射
    （`service_item_mapping`），不是药品映射表。此前费用侧只查药品映射，
    服务项目明细**必然**报"未找到生效的医保编码映射"。

    还要核**立项指南的新旧项目对应**（FR-COST-08）：明细写的是旧项目号时，
    要说明它对应哪个新项目；旧项目已停用而新项目在编码库尚未生效 → 未判定。
    """
    assert_resolved(version_key)
    day = version_key.service_date
    reviews: list[FeeLineReview] = []
    backlog: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    covered = 0
    triple = version_key.version_triple

    for index, line in enumerate(lines, start=1):
        name = (line.get("name") or "").strip()
        local_code = (line.get("local_code") or "").strip() or None
        line_ref = str(line.get("line_ref") or f"S{index}")
        clues: list[CodingClue] = []
        undetermined: str | None = None
        mapped_code: str | None = None
        alignment: dict[str, Any] | None = None

        links = [
            r for r in session.scalars(
                select(ServiceItemMapping).where(
                    ServiceItemMapping.local_code == local_code
                )
            ).all() if _valid_at(day, r.effective_from, r.effective_to)
        ] if local_code else []
        if not links:
            undetermined = (f"院内收费项目码 {local_code} 没有生效的服务项目映射"
                            if local_code else "缺少院内收费项目码，要素缺失")
            clues.append(CodingClue(
                category=CATEGORY_INFO_MISSING, rule_code=RULE_CODE_MISSING,
                quote=f"服务项目明细缺少有效的院内项目映射（{local_code or '未提供'}）",
                source_ref="service_item_mapping（服务项目映射表）",
                version_triple=triple, confidence=0.95,
                undetermined_reason=undetermined,
                detail={"local_code": local_code, "name": name},
            ))
            backlog.append({"line_ref": line_ref, "local_code": local_code,
                            "name": name, "reason": "服务项目映射缺失",
                            "hint": "补录院内收费项目 ↔ 医疗服务项目编码映射"})
        else:
            primary = [r for r in links if r.service_code]
            if len(primary) > 1:
                undetermined = f"院内项目 {local_code} 映射到多个医疗服务项目编码且无主用标记"
                clues.append(CodingClue(
                    category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                    quote=f"院内项目 {local_code} 映射到 {len(primary)} 个医疗服务项目编码",
                    source_ref="service_item_mapping（服务项目映射表）",
                    version_triple=triple, confidence=0.85,
                    undetermined_reason=undetermined,
                    detail={"local_code": local_code,
                            "candidates": [r.service_code for r in primary]},
                ))
                backlog.append({"line_ref": line_ref, "local_code": local_code,
                                "name": name, "reason": "服务项目映射不唯一",
                                "hint": "保留唯一主用映射"})
            else:
                link = primary[0]
                mapped_code = link.service_code
                entry, hit_systems = _lookup_code(session, mapped_code,
                                                  PRICE_ITEM_SYSTEM, day)
                if entry is None:
                    undetermined = f"医疗服务项目编码 {mapped_code} 在编码库中无生效版本"
                    clues.append(CodingClue(
                        category=CATEGORY_CODE_INVALID, rule_code=RULE_CODE_INVALID,
                        quote=f"医疗服务项目编码 {mapped_code} 在编码库中不存在或不在生效期内",
                        source_ref="code_mapping（编码库）",
                        version_triple=triple, confidence=0.95,
                        undetermined_reason=undetermined,
                        detail={"code": mapped_code, "service_date": day.isoformat()},
                    ))
                    backlog.append({"line_ref": line_ref, "local_code": local_code,
                                    "name": name, "reason": "服务项目编码不在生效期内",
                                    "hint": "核对编码库月度版本与该编码的生效区间"})
                else:
                    if link.old_service_code:
                        mapping = _price_item_alignment(session, link.old_service_code, day)
                        if mapping is None:
                            alignment = {
                                "old_code": link.old_service_code, "new_code": None,
                                "guide_batch": None, "new_code_active": False,
                                "note": "该旧项目号尚未在立项指南映射表中登记",
                            }
                            undetermined = undetermined or (
                                f"明细使用的旧项目号 {link.old_service_code} 尚未在立项指南"
                                "映射表中登记，项目版本无法对齐"
                            )
                            clues.append(CodingClue(
                                category=PRICE_ITEM_MISALIGNED, rule_code=RULE_PRICE_ITEM,
                                quote=f"旧项目 {link.old_service_code} 未登记对应的新项目",
                                source_ref="price_item_mapping（立项指南新旧项目映射）",
                                version_triple=triple, confidence=0.8,
                                undetermined_reason=undetermined,
                                detail=alignment,
                            ))
                            backlog.append({
                                "line_ref": line_ref, "local_code": local_code,
                                "name": name, "reason": "旧项目号未登记新项目对应",
                                "hint": "补录立项指南新旧项目映射后重新提交",
                            })
                        else:
                            alignment = mapping
                            if mapping.get("ambiguous"):
                                undetermined = undetermined or (
                                    f"旧项目号 {mapping['old_code']} 在立项指南中对应 "
                                    f"{len(mapping.get('candidates') or [])} 个新项目，"
                                    "新旧项目映射不唯一，无法唯一确定版本"
                                )
                                clues.append(CodingClue(
                                    category=PRICE_ITEM_MISALIGNED,
                                    rule_code=RULE_PRICE_ITEM,
                                    quote=(f"旧项目 {mapping['old_code']} 对应 "
                                           f"{len(mapping.get('candidates') or [])} 个新项目，"
                                           "新旧项目映射不唯一"),
                                    source_ref="price_item_mapping（立项指南新旧项目映射）",
                                    version_triple=triple, confidence=0.8,
                                    undetermined_reason=undetermined,
                                    detail=mapping,
                                ))
                                backlog.append({
                                    "line_ref": line_ref, "local_code": local_code,
                                    "name": name, "reason": "价格项目新旧映射不唯一",
                                    "hint": "同一旧项目号只保留一条生效的新项目对应关系",
                                })
                            elif not mapping["new_code_active"]:
                                undetermined = undetermined or (
                                    f"价格项目 {mapping['old_code']} 已按立项指南换版为 "
                                    f"{mapping['new_code']}，但新项目在编码库中尚无生效版本"
                                )
                                clues.append(CodingClue(
                                    category=PRICE_ITEM_MISALIGNED,
                                    rule_code=RULE_PRICE_ITEM,
                                    quote=(f"旧项目 {mapping['old_code']} 对应新项目 "
                                           f"{mapping['new_code']}"),
                                    source_ref=mapping["source_ref"]
                                    or "price_item_mapping（立项指南新旧项目映射）",
                                    version_triple=triple, confidence=0.85,
                                    undetermined_reason=undetermined,
                                    detail=mapping,
                                ))
                                backlog.append({
                                    "line_ref": line_ref, "local_code": local_code,
                                    "name": name, "reason": "价格项目版本不对齐",
                                    "hint": "按立项指南换版补录新项目编码后重新提交",
                                })

        is_covered = mapped_code is not None and not undetermined
        if is_covered:
            covered += 1
        else:
            key = undetermined or "其他未判定"
            reasons[key] = reasons.get(key, 0) + 1
        reviews.append(FeeLineReview(
            line_ref=line_ref, name=name, local_code=local_code, mapped_code=mapped_code,
            covered=is_covered, clues=tuple(clues), price_item_alignment=alignment,
        ))

    total = len(lines)
    return FeeReviewResult(
        lines=tuple(reviews),
        coverage={
            "covered_lines": covered,
            "total_lines": total,
            "undetermined_lines": total - covered,
            "reasons": reasons,
        },
        mapping_backlog=tuple(backlog),
    )

def review_lines(
    session: Session,
    lines: list[dict[str, Any]],
    version_key: VersionKey,
    *,
    mapping_type: str = MAPPING_DRUG,
) -> FeeReviewResult:
    """费用明细的编码核查**统一入口**：按明细类型分流后合并结果。

    药品 / 耗材走药品映射表（`code_mapping_link`），服务项目走 M4
    （`service_item_mapping`）——服务项目不在药品目录里，
    用药品映射去查它必然报"未找到生效的医保编码映射"。
    """
    for index, item in enumerate(lines, start=1):
        item.setdefault("line_ref", f"L{index}")

    # 按明细类型分流（FR-CAT-03）：
    #   · 药品     → M1 映射表
    #   · 耗材     → M2 映射表（**不是**药品映射）
    #   · 服务项目 → M4 服务项目映射
    #
    # 此前只把服务项目分流走，**耗材被当成药品行**送进 review_fee_lines
    # （默认 MAPPING_DRUG）→ M2 链接查不到 → 误报"映射缺失"、
    # mapped_code=None → 又落进 gate.py 的 drug_like=True 分支 →
    # 出"目录不符"违规线索（R10-B11）。
    #
    # 耗材走**自己的**映射表：查不到就是查不到，
    # 但不能因此被判成"药品不在目录"。
    def _kind(item: dict[str, Any]) -> str:
        return str(item.get("mapping_type") or "").strip().lower()

    drug_lines = [
        item for item in lines
        if _kind(item) not in (SERVICE_ITEM_TYPE, CONSUMABLE_TYPE)
    ]
    consumable_lines = [item for item in lines if _kind(item) == CONSUMABLE_TYPE]
    service_lines = [item for item in lines if _kind(item) == SERVICE_ITEM_TYPE]
    drug = review_fee_lines(session, drug_lines, version_key, mapping_type=mapping_type)
    consumable = review_fee_lines(
        session, consumable_lines, version_key, mapping_type=MAPPING_CONSUMABLE)
    service = review_service_items(session, service_lines, version_key)
    merged = {
        row.line_ref: row
        for row in list(drug.lines) + list(consumable.lines) + list(service.lines)
    }
    covered = sum(1 for row in merged.values() if row.covered)
    reasons: dict[str, int] = {}
    for row in merged.values():
        if not row.covered:
            reason = next((c.undetermined_reason for c in row.clues
                           if c.undetermined_reason), "其他未判定")
            reasons[reason] = reasons.get(reason, 0) + 1
    return FeeReviewResult(
        lines=tuple(merged[ref] for ref in (item.get("line_ref") for item in lines)
                     if ref in merged),
        coverage={
            "covered_lines": covered,
            "total_lines": len(lines),
            "undetermined_lines": len(lines) - covered,
            "reasons": reasons,
        },
        mapping_backlog=(
            tuple(drug.mapping_backlog)
            + tuple(consumable.mapping_backlog)
            + tuple(service.mapping_backlog)
        ),
    )
