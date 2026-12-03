"""费用侧（闸门一）组合入口：目录（1.4）+ 编码（1.5）+ 支付范围（1.6）+ 限价（1.7）。

把四块能力串成一次费用侧核对，产出统一的线索集、覆盖率与两类待办池。
双闸门并行与跨闸门冲突检测属编排运行时（增量 1.10），本模块只做闸门一内部。

历次评审修订：
  · **补上「目录不符」线索**（R4-B7）：目录未精确命中时只进覆盖率计数、不出线索，
    等于"费用明细根本没核到"却看不出来；现在出线索并带候选集。
  · **覆盖率拆成三栏**（R4-Q1）：`covered` 容易被读成"核过且没问题"，
    现在同时给出「已核完且无线索 / 已核完但有线索 / 未判定」。
  · **数据治理待办**（R4-Q4）：单位或规格不可比本质是数据治理问题，
    只体现在覆盖率计数里治理侧看不到积压；现在单列 governance_backlog。
  · **状态比较一律用常量**（R5-S8）：此前用 "unknown" / "compliant" 等
    字符串字面量比较，与 `SCOPE_*` / `PRICE_*` 常量各说各话。
  · **线索带主体键与分组**（R5-S3 / R5-S2 / R5-Q4）：每条线索标注
    `subject_type` / `subject_ref`（费用明细号）与 `group`，
    编排层据此做跨闸门合并，提示类不与违规类混计。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from ..catalog.query import MATCH_CANDIDATE, MATCH_EXACT, PURPOSE_EXISTENCE, query_catalog
from ..models.coding import CODE_SYSTEMS
from ..catalog.version import VersionKey, assert_resolved, canonical_region_codes
from ..coding.review import code_system_of, review_lines
from ..elements import case_elements
from ..rules.resolver import (
    LedgerEvaluator,
    bind_clues,
    fee_line_facts,
)
from ..codes import (
    CATEGORY_GROUP,
    CATEGORY_INFO_MISSING,
    PROTOCOL_OUT,
    RULE_INFO,
    RULE_PROTOCOL,
    CATALOG_CANDIDATE,
    CATALOG_NOT_FOUND,
    GROUP_ADVISORY,
    GROUP_CANDIDATE,
    GROUP_VIOLATION,
    RULE_CATALOG,
    SUBJECT_FEE_LINE,
)
from .protocol import (
    PROTOCOL_EXPIRED,
    PROTOCOL_NOT_STARTED,
    evaluate_protocol_status,
)
from .price import (
    PRICE_COMPLIANT,
    PRICE_OVER_LIMIT,
    PRICE_SPEC_MISMATCH,
    PRICE_UNIT_MISMATCH,
    PRICE_UNKNOWN,
    evaluate_price,
)
from .scope import (
    SCOPE_MATCHED,
    SCOPE_NOT_MATCHED,
    SCOPE_NOT_RESTRICTED,
    SCOPE_UNKNOWN,
    evaluate_scope,
)

# 明细类型（mapping_type）是**受控枚举**（PRD 9.4 数据假设 / R11-Q-6'）：
# 值来自院内接口适配层，须先归一。R12-S-20'：此前只认英文字面值，
# 'consumables' / '服务项目' / '耗材' / 'service' 全部回落成**药品行** ——
# B-11（耗材走药品路径）的原后果复发：假「目录不符」+ 假跨闸门冲突。
MAPPING_TYPE_ALIASES: dict[str, str] = {
    "service_item": "service_item",
    "service": "service_item",
    "serviceitem": "service_item",
    "服务项目": "service_item",
    "医疗服务项目": "service_item",
    "consumable": "consumable",
    "consumables": "consumable",
    "耗材": "consumable",
    "医用耗材": "consumable",
}


@dataclass(frozen=True)
class CostGateResult:
    """费用侧核对结果。"""

    lines: tuple[dict[str, Any], ...] = ()
    clues: tuple[dict[str, Any], ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    mapping_backlog: tuple[dict[str, Any], ...] = ()
    governance_backlog: tuple[dict[str, Any], ...] = ()
    # 台账接线摘要（R10-B1）：判定层用了哪条台账规则、哪些族还没发布
    rule_binding: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lines": list(self.lines),
            "clues": list(self.clues),
            "coverage": self.coverage,
            "mapping_backlog": list(self.mapping_backlog),
            "governance_backlog": list(self.governance_backlog),
            "rule_binding": dict(self.rule_binding),
        }


def _annotate(clue: dict[str, Any], line_ref: str) -> dict[str, Any]:
    """给线索补齐主体键与分组（R5-S3 / R5-S2 / R5-Q4）。"""
    clue.setdefault("subject_type", SUBJECT_FEE_LINE)
    clue.setdefault("subject_ref", line_ref)
    clue.setdefault("group", CATEGORY_GROUP.get(clue.get("category", ""), GROUP_ADVISORY))
    return clue


def run_cost_gate(
    session: Session,
    lines: list[dict[str, Any]],
    version_key: VersionKey,
    *,
    diagnoses: list[dict[str, Any]] | None = None,
    department: str | None = None,
) -> CostGateResult:
    """对一批费用明细执行闸门一核对。"""
    # 版本未唯一解析 → 直接阻断，不进入判定（R3-B5）
    assert_resolved(version_key)
    diagnoses = diagnoses or []
    # 按明细类型分流：药品/耗材走药品映射，服务项目走 M4 映射（FR-CAT-03 / FR-COST-08）
    coding = review_lines(session, lines, version_key)
    coding_by_ref = {r.line_ref: r for r in coding.lines}
    regions = canonical_region_codes(version_key)

    out_lines: list[dict[str, Any]] = []
    all_clues: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    governance: list[dict[str, Any]] = []
    covered = 0
    clued = 0
    clean = 0
    # 台账接线用的事实与编码（R10-B1）
    facts_by_ref: dict[str, dict[str, Any]] = {}
    codes_by_ref: dict[str, Any] = {}
    ledger = LedgerEvaluator(
        session, day=version_key.service_date,
        regions=regions, department=department,
    )

    for index, line in enumerate(lines, start=1):
        line_ref = str(line.get("line_ref") or f"L{index}")
        name = (line.get("name") or "").strip()
        spec = (line.get("spec") or "").strip() or None
        price = line.get("price")
        unit = (line.get("unit") or "").strip() or None

        line_clues: list[dict[str, Any]] = []
        line_reasons: list[str] = []
        scope_elements: tuple[str, ...] = ()

        coding_row = coding_by_ref.get(line_ref)
        if coding_row is not None:
            line_clues.extend(_annotate(c.to_dict(), line_ref) for c in coding_row.clues)

        # --- 编码体系分流（FR-CAT-03 / FR-COST-08）---
        # 服务项目、耗材、诊断类编码**不适用**药品目录与药品限价；
        # 仍按药品去查目录会把每一行服务项目都误报成"目录不符"。
        code_system = None
        type_unknown = False
        mapped_code = coding_row.mapped_code if coding_row is not None else None
        if mapped_code:
            code_system = code_system_of(session, mapped_code,
                                         version_key.service_date)
        # 编码体系分流（FR-CAT-03）：
        #   · 药品分类与代码 → 按药品判定（目录 / 支付范围 / 限价都适用）
        #   · 医用耗材 / 医疗服务项目 / ICD-* → **不适用**药品目录与限价
        #   · **体系无法识别** → 不得默认走任一侧
        #
        # 此前 `code_system in (None, "药品分类与代码")` 把"体系未知"和
        # "体系为空"一并当成了药品以外，于是：
        #   · 未知体系 → drug_like=False → catalog_ok 被强制置 True
        #     → 目录 / 支付范围 / 限价**全部跳过**，整行免检放行；
        #   · 单价 9999 元的明细也判 covered=True、零线索。
        #
        # 方向是**放行**——这是最坏的方向。CR-1「不确定取更不出结论的一侧」：
        # 体系认不出来，就不能判定它不适用；应出「编码体系不可识别」线索
        # 并计入未判定，而不是当成"非药品行"跳过。
        #
        # **注意区分两种"没有体系"**：
        #   · 压根没有映射出医保码（映射缺失 / 要素缺失）
        #     → 编码层已经出过线索了，不能再叠一条"体系不可识别"；
        #     且此时按药品判定（目录比对照做），否则会漏掉"目录不符"；
        #   · 有医保码但查不到它属于哪套体系（脏数据）
        #     → 这才是"体系不可识别"，必须出线索并计入未判定。
        # 行内已声明类型时**以行内为准**（R11-Z-8）：
        # 服务项目 / 耗材即使没有 M4 映射，也不能回落成药品行 ——
        # 此前回落成药品行 → 被查目录 → 报"目录不符"假违规，
        # 还被跨闸门冲突检测当成"处方里没有这个药"，逼双岗为不存在的冲突各签一次。
        row_type_raw = str(line.get("mapping_type") or "").strip()
        row_type = (MAPPING_TYPE_ALIASES.get(row_type_raw.lower())
                    if row_type_raw else "")
        mapping_type_unknown = (
            row_type_raw if row_type_raw and not row_type else None
        )
        if mapping_type_unknown:
            # 受控枚举外的取值 → **不可识别**（R12-S-20'）：
            # 既不得回落成药品行（会出假「目录不符」+ 假跨闸门冲突），
            # 也不得静默按药品放行 —— 出线索 + 治理待办，人工确认这一行是什么。
            drug_like = False
            system_unknown = False
            type_unknown = True
        elif row_type in ("service_item", "consumable"):
            drug_like = False
            system_unknown = False
        elif not mapped_code:
            # 没有医保码：体系无从谈起，编码层已负责报缺失。
            drug_like = True
            system_unknown = False
        elif code_system is None:
            drug_like = False
            system_unknown = True
        elif code_system == "药品分类与代码":
            drug_like = True
            system_unknown = False
        elif code_system in CODE_SYSTEMS:
            # 明确是耗材 / 医疗服务项目 / 诊断类编码 → 不适用药品目录与限价
            drug_like = False
            system_unknown = False
        else:
            # 体系取值**不在五大体系内** → 不可识别（R10-B5）。
            # 此前这种取值落进 `else` 被当成"非药品行"整行免检放行，
            # 单价 9999 元的明细也能 covered=True、零线索。
            drug_like = False
            system_unknown = True

        # 本行的编码集合（台账锚点匹配用）：**要在台账求值之前算好**（R12-Z-4''）
        codes = {c for c in (line.get("local_code"), line.get("code"), mapped_code) if c}

        # --- 目录（1.4）：未精确命中要出线索（R4-B7）---
        cat = query_catalog(session, name=name, spec=spec, purpose=PURPOSE_EXISTENCE,
                            version_key=version_key) if drug_like else None
        entry = cat.entries[0].entry if (cat is not None and cat.entries) else None
        catalog_ok = bool(cat is not None and cat.match_type == MATCH_EXACT
                          and entry is not None)
        if type_unknown:
            # 明细类型不可识别（R12-S-20'）→ 该行按哪套标准判都说不准，
            # 出线索 + 进治理待办，**不得**静默按药品行放行。
            catalog_ok = False
            line_clues.append(_annotate({
                "category": CATEGORY_INFO_MISSING,
                "rule_code": RULE_INFO,
                "quote": (
                    f"明细类型 mapping_type={mapping_type_unknown!r} 不在受控枚举内"
                    "（service_item / consumable），无法判断该行适用哪套判定标准"
                ),
                "source_ref": "case_input（院内接口适配层）",
                "version_triple": version_key.version_triple,
                "confidence": 0.9,
                "undetermined_reason": (
                    "明细类型取值不在受控枚举内，需由院内接口适配层归一"
                ),
                "detail": {
                    "mapping_type": mapping_type_unknown,
                    "known_values": sorted(set(MAPPING_TYPE_ALIASES.values())),
                },
            }, line_ref))
            line_reasons.append("明细类型不可识别，无法判断适用的判定标准")
        elif system_unknown:
            # 编码体系不可识别：该行无法判定适用哪套标准 →
            # 出线索、计入未判定，**不得**当成"非药品行"免检放行（R10-B5）。
            catalog_ok = False
            line_clues.append(_annotate({
                "category": CATEGORY_INFO_MISSING,
                "rule_code": RULE_INFO,
                "quote": (
                    f"医保编码 {mapped_code} 所属体系无法识别，"
                    "无法判断该明细适用哪套编码标准（不得按任一侧默认放行）"
                ),
                "source_ref": "code_mapping（编码库）",
                "version_triple": version_key.version_triple,
                "confidence": 0.95,
                "undetermined_reason": "编码体系不可识别，需确认该编码归属哪套标准",
                "detail": {
                    "code": mapped_code,
                    "code_system": code_system,
                    "known_systems": list(CODE_SYSTEMS),
                },
            }, line_ref))
            line_reasons.append("编码体系不可识别，无法判断适用的判定标准")
        elif not drug_like:
            # 非药品行：目录比对不适用（服务项目不在药品目录里）
            catalog_ok = True
        if not catalog_ok and cat is not None:
            category = CATALOG_CANDIDATE if cat.match_type == MATCH_CANDIDATE else CATALOG_NOT_FOUND
            line_clues.append(_annotate({
                "category": category,
                "rule_code": RULE_CATALOG,
                "quote": (cat.undetermined_reason if cat is not None else "")
                or f"目录版本 {version_key.catalog_version} 未精确命中「{name}」",
                "source_ref": f"drug_catalog（目录版本 {version_key.catalog_version}）",
                "version_triple": version_key.version_triple,
                "confidence": 0.9,
                "undetermined_reason": None,
                "detail": {
                    "name": name, "spec": spec,
                    "match_type": cat.match_type if cat is not None else "not_applicable",
                    "candidates": [c.to_dict() for c in cat.candidates] if cat else [],
                },
            }, line_ref))
            line_reasons.append(f"目录未精确命中（{cat.match_type}）")

        # --- 协议期（FR-CAT-07）：协议期外的支付状态不可判定 ---
        if entry is not None:
            protocol = evaluate_protocol_status(session, entry, version_key.service_date)
            if protocol.state in (PROTOCOL_EXPIRED, PROTOCOL_NOT_STARTED):
                line_reasons.append(protocol.reason or "协议期外，支付状态不可判定")
                line_clues.append(_annotate({
                    "category": PROTOCOL_OUT,
                    "rule_code": RULE_PROTOCOL,
                    "quote": protocol.scope_text or protocol.reason or "",
                    "source_ref": entry.source_ref or "drug_protocol（协议期）",
                    "version_triple": version_key.version_triple,
                    "confidence": 0.9,
                    "undetermined_reason": protocol.reason,
                    "detail": {
                        "name": name, "spec": spec,
                        "protocol": protocol.to_dict(),
                        "protocol_start": protocol.protocol_start.isoformat()
                        if protocol.protocol_start else None,
                        "protocol_end": protocol.protocol_end.isoformat()
                        if protocol.protocol_end else None,
                        "field": "drug_protocol",
                    },
                }, line_ref))

        # --- 支付范围（1.6）：非药品行不适用 ---
        scope_state = SCOPE_UNKNOWN if drug_like else "not_applicable"
        if entry is not None and drug_like and entry.restriction_text:
            scope = evaluate_scope(
                session,
                restriction_text=entry.restriction_text,
                diagnoses=diagnoses,
                version_key=version_key,
                source_ref=entry.source_ref,
            )
            scope_state = scope.state
            scope_elements = tuple(scope.case_elements)
            if scope.clue:
                line_clues.append(_annotate(scope.clue, line_ref))
            if not scope.determined:
                line_reasons.append(scope.reason or "限定支付范围未判定")
                governance.extend(scope.governance)
        elif entry is not None:
            scope_state = SCOPE_NOT_RESTRICTED if drug_like else "not_applicable"

        # --- 台账**新增**限定：条目本身没有内置限定，但台账里发布了 COST-SCOPE 规则 ---
        # （R12-Z-4''）此前 facts["scope.elements"] / facts["scope.resolved"] 只在
        # `entry.restriction_text` 非空时才填 → 条目原无限定时 resolved=False →
        # `_ledger_says_violation` 恒返回 None → 台账 SCOPE 规则**永不可达**。
        # 「台账新增支付限定」是台账机制的核心价值（FR-RULE-01/02"参与判定"），
        # 这一整类场景此前**静默失效**，连"线索被丢弃"的痕迹都没有。
        # 现在：行上解析到 COST-SCOPE 族台账规则且条目无内置限定时，
        # 独立跑一次病例要素解析，把事实喂给台账 DSL。
        if drug_like and entry is not None and not scope_elements:
            scope_res = ledger.resolve("COST-SCOPE", line_ref, codes)
            if scope_res.rule is not None and scope_res.rule.dsl is not None:
                case_el = case_elements(session, diagnoses, version_key.service_date)
                scope_elements = tuple(case_el.codes)

        # --- 限价（1.7）：药品才有限价；服务项目/耗材不适用 ---
        price_state = PRICE_UNKNOWN if drug_like else "not_applicable"
        if entry is not None and drug_like:
            price_eval = evaluate_price(
                session,
                entry=entry,
                line_price=price,
                line_unit=unit,
                line_spec=spec,
                version_triple=version_key.version_triple,
                price_version=version_key.price_version,
                region_codes=regions,
                source_ref=entry.source_ref,
                day=version_key.service_date,
            )
            price_state = price_eval.state
            if price_eval.clue:
                line_clues.append(_annotate(price_eval.clue, line_ref))
            if price_state in (PRICE_UNIT_MISMATCH, PRICE_SPEC_MISMATCH):
                # 数据治理问题：单列待办，治理侧才看得到积压（R4-Q4）
                governance.append({
                    "line_ref": line_ref, "name": name,
                    "reason": "计价单位或规格不可比",
                    "detail": price_eval.reason,
                    "hint": "补齐费用明细的计价单位/规格，或在价格标准中登记可比口径",
                })
                line_reasons.append(price_eval.reason or "限价不可比")
            elif not price_eval.determined:
                line_reasons.append(price_eval.reason or "限价未判定")

        # --- 台账规则参与判定（R10-B1）---
        # 台账里已发布的规则**真的参与判定**：
        #   · 命中 → 出线索，依据是台账规则号 + 原条款文本；
        #   · 未命中但内置依据判了违规 → 口径冲突（bind_clues 里降为未判定）；
        #   · 属地增补比国家标准更严 → 以台账为准出线索（属地优先，FR-RULE-05）。
        facts = fee_line_facts(
            {"price": price, "unit": unit, "spec": spec},
            limit_price=getattr(entry, "limit_price", None) if entry is not None else None,
        )
        if scope_elements:
            facts["scope.elements"] = list(scope_elements)
        # 病例要素**可解析**与否：限定支付范围族的台账 DSL 表达的是"满足条件"，
        # 要素不可解析时是**未判定**而不是"不满足"（CR-1，R11-Z-2）。
        facts["scope.resolved"] = bool(scope_elements)
        facts_by_ref[line_ref] = facts
        codes_by_ref[line_ref] = codes
        for family in ("COST-LIMIT", "COST-SCOPE"):
            for hit in ledger.hits_for_line(family, line_ref, facts, codes):
                category = hit.detail.get("category")
                if any(c.get("category") == category for c in line_clues):
                    # 内置依据已经出过同类别线索 → 由 bind_clues 改写规则号即可，
                    # 不重复出线索（否则同一行会有两条同义线索）。
                    continue
                line_clues.append(_annotate({
                    "category": category,
                    "rule_code": hit.rule_code,
                    "rule_namespace": hit.namespace,
                    # 台账号统一放**顶层**（R12-S-7''）：此前台账自产线索放
                    # detail.official_no、bind_clues 改写的放顶层 rule_official_no，
                    # 消费方（看板 / 证据包 / 前端）要查两个位置。
                    "rule_official_no": hit.official_no,
                    "rule_binding": "台账发布",
                    "quote": hit.quote,
                    "source_ref": hit.source_ref,
                    "version_triple": version_key.version_triple,
                    "confidence": 0.9,
                    "undetermined_reason": None,
                    "detail": hit.detail,
                }, line_ref))

        code_ok = bool(coding_row and coding_row.covered)
        # not_applicable = 该判定线对这一行不适用（服务项目/耗材没有药品目录与限价），
        # 不适用**不等于**未判定，不能因此把行判成未覆盖。
        scope_ok = scope_state in (SCOPE_NOT_RESTRICTED, SCOPE_MATCHED, SCOPE_NOT_MATCHED,
                                   "not_applicable")
        price_ok = price_state in (PRICE_COMPLIANT, PRICE_OVER_LIMIT, "not_applicable")
        if not code_ok:
            # 带上编码核查给出的**具体**原因，别把"为什么没定"压成一句话
            detail_reason = None
            for clue in (coding_row.clues if coding_row is not None else ()):
                if clue.undetermined_reason:
                    detail_reason = clue.undetermined_reason
                    break
            line_reasons.append(detail_reason or "编码未确定")

        is_covered = catalog_ok and code_ok and scope_ok and price_ok
        if is_covered:
            covered += 1
            if line_clues:
                clued += 1
            else:
                clean += 1
        else:
            if not line_reasons:
                # 兜底：有未判定状态却没有原因，本身就是缺陷，要看得见（R5-S8）
                line_reasons.append("未判定（原因缺失）")
            for reason in line_reasons:
                reasons[reason] = reasons.get(reason, 0) + 1

        generic_name = entry.generic_name if entry is not None else (
            cat.candidates[0].entry.generic_name
            if (cat is not None and cat.candidates) else name
        )
        out_lines.append({
            "line_ref": line_ref,
            "name": name,
            "generic_name": generic_name,
            "spec": spec,
            "dose": line.get("dose"),
            "dose_unit": line.get("dose_unit"),
            "dose_basis": line.get("dose_basis"),
            "catalog_match": cat.match_type if cat is not None else "not_applicable",
            # 本行是否按**药品**判定：服务项目 / 耗材 / 诊断类编码不适用
            # 药品目录与药品限价（FR-CAT-03 / FR-COST-08）。
            # 跨闸门冲突检测要靠它排除非药品行——否则服务项目收费会被
            # 报成"处方里没有这个药"（R10-B4）。
            "drug_like": drug_like,
            "mapped_code": coding_row.mapped_code if coding_row else None,
            "scope_state": scope_state,
            "price_state": price_state,
            "covered": is_covered,
            "undetermined_reasons": line_reasons,
            "clues": line_clues,
        })
        all_clues.extend(line_clues)

    # --- 台账接线（R10-B1）：线索的规则号改从生产规则集解析 ---
    rule_binding = bind_clues(
        session, all_clues,
        day=version_key.service_date,
        facts_by_ref=facts_by_ref,
        codes_by_ref=codes_by_ref,
        regions=regions,
        department=department,
    )

    total = len(lines)
    coverage = {
        "total_lines": total,
        "covered_lines": covered,          # 已核完（可能带线索）
        "clean_lines": clean,              # 已核完且无线索
        "clued_lines": clued,              # 已核完但有线索
        "undetermined_lines": total - covered,
        "reasons": reasons,
        "clue_count": len(all_clues),
        "violation_clues": sum(1 for c in all_clues if c.get("group") == GROUP_VIOLATION),
        "advisory_clues": sum(1 for c in all_clues if c.get("group") == GROUP_ADVISORY),
        "candidate_clues": sum(1 for c in all_clues if c.get("group") == GROUP_CANDIDATE),
    }
    return CostGateResult(
        lines=tuple(out_lines),
        clues=tuple(all_clues),
        coverage=coverage,
        mapping_backlog=coding.mapping_backlog,
        governance_backlog=tuple(governance),
        rule_binding=rule_binding.to_dict(),
    )
