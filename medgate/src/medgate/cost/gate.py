"""费用侧（闸门一）组合入口：编码（1.5）+ 支付范围（1.6）+ 限价（1.7）。

把三块能力串成一次费用侧核对，产出统一的线索集与覆盖率说明。
双闸门并行与跨闸门冲突检测属编排运行时（增量 1.10），本模块只做闸门一内部。

覆盖率口径（FR-COST-05）：
  covered = 该条费用明细「目录命中 + 编码确定 + 支付范围已判定 + 限价已判定」
  未判定 = 其余情形，每条给出原因（限价不可判定、要素未覆盖、映射缺失……）
未判定不是"通过"，也不是"违规"，只是**这一条还没核完**。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from ..catalog.query import MATCH_EXACT, PURPOSE_EXISTENCE, query_catalog
from ..catalog.version import VersionKey, assert_resolved
from ..coding.review import review_fee_lines
from .price import evaluate_price
from .scope import evaluate_scope


@dataclass(frozen=True)
class CostGateResult:
    """费用侧核对结果。"""

    lines: tuple[dict[str, Any], ...] = ()
    clues: tuple[dict[str, Any], ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    mapping_backlog: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "lines": list(self.lines),
            "clues": list(self.clues),
            "coverage": self.coverage,
            "mapping_backlog": list(self.mapping_backlog),
        }


def run_cost_gate(
    session: Session,
    lines: list[dict[str, Any]],
    version_key: VersionKey,
    *,
    diagnoses: list[dict[str, Any]] | None = None,
) -> CostGateResult:
    """对一批费用明细执行闸门一核对（编码 + 支付范围 + 限价）。"""
    # 版本未唯一解析 → 直接阻断，不进入判定（R3-B5 精神）
    assert_resolved(version_key)
    diagnoses = diagnoses or []
    coding = review_fee_lines(session, lines, version_key)
    coding_by_ref = {r.line_ref: r for r in coding.lines}

    regions = tuple(x for x in (version_key.province, version_key.region, "CN") if x)
    out_lines: list[dict[str, Any]] = []
    all_clues: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    covered = 0

    for index, line in enumerate(lines, start=1):
        line_ref = str(line.get("line_ref") or f"L{index}")
        name = (line.get("name") or "").strip()
        spec = (line.get("spec") or "").strip() or None
        price = line.get("price")
        unit = (line.get("unit") or "").strip() or None

        cat = query_catalog(session, name=name, spec=spec, purpose=PURPOSE_EXISTENCE,
                             version_key=version_key)
        entry = cat.entries[0].entry if cat.entries else None
        catalog_ok = cat.match_type == MATCH_EXACT and entry is not None

        line_clues: list[dict[str, Any]] = []
        coding_row = coding_by_ref.get(line_ref)
        if coding_row is not None:
            line_clues.extend(c.to_dict() for c in coding_row.clues)

        # 支付范围（1.6）：目录命中才有限定条款可比
        scope_state = "unknown"
        if entry is not None and entry.restriction_text:
            scope = evaluate_scope(
                session,
                restriction_text=entry.restriction_text,
                diagnoses=diagnoses,
                version_triple=version_key.version_triple,
                source_ref=entry.source_ref,
            )
            scope_state = scope.state
            if scope.clue:
                line_clues.append(scope.clue)
        elif entry is not None:
            scope_state = "not_restricted"

        # 限价（1.7）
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
            )
            price_state = price_eval.state
            if price_eval.clue:
                line_clues.append(price_eval.clue)

        code_ok = bool(coding_row and coding_row.covered)
        scope_ok = scope_state in ("not_restricted", "matched", "not_matched")
        price_ok = price_state in ("compliant", "over_limit")

        is_covered = catalog_ok and code_ok and scope_ok and price_ok
        if is_covered:
            covered += 1
        else:
            if not catalog_ok:
                reason = f"目录未精确命中（{cat.match_type}）"
            elif not code_ok:
                reason = "编码未确定"
            elif not scope_ok:
                reason = "限定支付范围未判定"
            else:
                reason = "限价未判定"
            reasons[reason] = reasons.get(reason, 0) + 1

        out_lines.append({
            "line_ref": line_ref,
            "name": name,
            "catalog_match": cat.match_type,
            "mapped_code": coding_row.mapped_code if coding_row else None,
            "scope_state": scope_state,
            "price_state": price_state,
            "covered": is_covered,
            "clues": line_clues,
        })
        all_clues.extend(line_clues)

    total = len(lines)
    coverage = {
        "covered_lines": covered,
        "total_lines": total,
        "undetermined_lines": total - covered,
        "reasons": reasons,
        "clue_count": len(all_clues),
    }
    return CostGateResult(
        lines=tuple(out_lines),
        clues=tuple(all_clues),
        coverage=coverage,
        mapping_backlog=coding.mapping_backlog,
    )
