"""费用侧（闸门一）组合入口：目录（1.4）+ 编码（1.5）+ 支付范围（1.6）+ 限价（1.7）。

把四块能力串成一次费用侧核对，产出统一的线索集、覆盖率与两类待办池。
双闸门并行与跨闸门冲突检测属编排运行时（增量 1.10），本模块只做闸门一内部。

第 4 轮评审修订：
  · **补上「目录不符」线索**（R4-B7）：目录未精确命中时只进覆盖率计数、不出线索，
    等于"费用明细根本没核到"却看不出来；现在出线索并带候选集。
  · **覆盖率拆成三栏**（R4-Q1）：`covered` 容易被读成"核过且没问题"，
    现在同时给出「已核完且无线索 / 已核完但有线索 / 未判定」。
  · **数据治理待办**（R4-Q4 / R4-S4）：单位或规格不可比本质是数据治理问题，
    只体现在覆盖率计数里治理侧看不到积压；现在单列 governance_backlog。
  · **每条明细带未判定原因**（R4-S4），不再只有聚合计数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from ..catalog.query import MATCH_CANDIDATE, MATCH_EXACT, PURPOSE_EXISTENCE, query_catalog
from ..catalog.version import VersionKey, assert_resolved, canonical_region_codes
from ..coding.review import review_fee_lines
from .codes import CATALOG_CANDIDATE, CATALOG_NOT_FOUND, RULE_CATALOG
from .price import PRICE_UNIT_MISMATCH, PRICE_SPEC_MISMATCH, evaluate_price
from .scope import SCOPE_MATCHED, SCOPE_NOT_MATCHED, SCOPE_NOT_RESTRICTED, evaluate_scope


@dataclass(frozen=True)
class CostGateResult:
    """费用侧核对结果。"""

    lines: tuple[dict[str, Any], ...] = ()
    clues: tuple[dict[str, Any], ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    mapping_backlog: tuple[dict[str, Any], ...] = ()
    governance_backlog: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "lines": list(self.lines),
            "clues": list(self.clues),
            "coverage": self.coverage,
            "mapping_backlog": list(self.mapping_backlog),
            "governance_backlog": list(self.governance_backlog),
        }


def run_cost_gate(
    session: Session,
    lines: list[dict[str, Any]],
    version_key: VersionKey,
    *,
    diagnoses: list[dict[str, Any]] | None = None,
) -> CostGateResult:
    """对一批费用明细执行闸门一核对。"""
    # 版本未唯一解析 → 直接阻断，不进入判定（R3-B5）
    assert_resolved(version_key)
    diagnoses = diagnoses or []
    coding = review_fee_lines(session, lines, version_key)
    coding_by_ref = {r.line_ref: r for r in coding.lines}
    regions = canonical_region_codes(version_key)

    out_lines: list[dict[str, Any]] = []
    all_clues: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    governance: list[dict[str, Any]] = []
    covered = 0
    clued = 0
    clean = 0

    for index, line in enumerate(lines, start=1):
        line_ref = str(line.get("line_ref") or f"L{index}")
        name = (line.get("name") or "").strip()
        spec = (line.get("spec") or "").strip() or None
        price = line.get("price")
        unit = (line.get("unit") or "").strip() or None

        line_clues: list[dict[str, Any]] = []
        line_reasons: list[str] = []

        coding_row = coding_by_ref.get(line_ref)
        if coding_row is not None:
            line_clues.extend(c.to_dict() for c in coding_row.clues)

        # --- 目录（1.4）：未精确命中要出线索（R4-B7）---
        cat = query_catalog(session, name=name, spec=spec, purpose=PURPOSE_EXISTENCE,
                            version_key=version_key)
        entry = cat.entries[0].entry if cat.entries else None
        catalog_ok = cat.match_type == MATCH_EXACT and entry is not None
        if not catalog_ok:
            category = CATALOG_CANDIDATE if cat.match_type == MATCH_CANDIDATE else CATALOG_NOT_FOUND
            line_clues.append({
                "category": category,
                "rule_code": RULE_CATALOG,
                "quote": cat.undetermined_reason or f"目录版本 {version_key.catalog_version} 未精确命中「{name}」",
                "source_ref": f"drug_catalog（目录版本 {version_key.catalog_version}）",
                "version_triple": version_key.version_triple,
                "confidence": 0.9,
                "undetermined_reason": None,
                "detail": {
                    "name": name, "spec": spec,
                    "match_type": cat.match_type,
                    "candidates": [c.to_dict() for c in cat.candidates],
                },
            })
            line_reasons.append(f"目录未精确命中（{cat.match_type}）")

        # --- 支付范围（1.6）---
        scope_state = "unknown"
        if entry is not None and entry.restriction_text:
            scope = evaluate_scope(
                session,
                restriction_text=entry.restriction_text,
                diagnoses=diagnoses,
                version_key=version_key,
                source_ref=entry.source_ref,
            )
            scope_state = scope.state
            if scope.clue:
                line_clues.append(scope.clue)
            if not scope.determined:
                line_reasons.append(scope.reason or "限定支付范围未判定")
        elif entry is not None:
            scope_state = SCOPE_NOT_RESTRICTED

        # --- 限价（1.7）---
        price_state = "unknown"
        if entry is not None:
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
                catalog_version=version_key.catalog_version,
            )
            price_state = price_eval.state
            if price_eval.clue:
                line_clues.append(price_eval.clue)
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

        code_ok = bool(coding_row and coding_row.covered)
        scope_ok = scope_state in (SCOPE_NOT_RESTRICTED, SCOPE_MATCHED, SCOPE_NOT_MATCHED)
        price_ok = price_state in ("compliant", "over_limit")

        if not code_ok:
            line_reasons.append("编码未确定")
        if not scope_ok and scope_state == "unknown" and not line_reasons:
            line_reasons.append("限定支付范围未判定")

        is_covered = catalog_ok and code_ok and scope_ok and price_ok
        if is_covered:
            covered += 1
            if line_clues:
                clued += 1
            else:
                clean += 1
        else:
            for reason in line_reasons or ["未判定"]:
                reasons[reason] = reasons.get(reason, 0) + 1

        out_lines.append({
            "line_ref": line_ref,
            "name": name,
            "catalog_match": cat.match_type,
            "mapped_code": coding_row.mapped_code if coding_row else None,
            "scope_state": scope_state,
            "price_state": price_state,
            "covered": is_covered,
            "undetermined_reasons": line_reasons,
            "clues": line_clues,
        })
        all_clues.extend(line_clues)

    total = len(lines)
    coverage = {
        "total_lines": total,
        "covered_lines": covered,          # 已核完（可能带线索）
        "clean_lines": clean,              # 已核完且无线索
        "clued_lines": clued,              # 已核完但有线索
        "undetermined_lines": total - covered,
        "reasons": reasons,
        "clue_count": len(all_clues),
    }
    return CostGateResult(
        lines=tuple(out_lines),
        clues=tuple(all_clues),
        coverage=coverage,
        mapping_backlog=coding.mapping_backlog,
        governance_backlog=tuple(governance),
    )
