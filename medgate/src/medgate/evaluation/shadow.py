"""影子运行（增量 1.14，PRD 12.6 E3 / 9.5 S9 / FR-RULE-06）。

**影子运行 = 只记录不干预**：生产规则集照常跑，但结论不进人工工作台，
只与人工签核结论比对，产出误报 / 漏报报告，作为规则迭代输入。

三类差异：

  误报（false positive）  规则报了，但人工驳回
  漏报（false negative）  人工认可了，但规则没报
  无依据线索             线索的规则号不在生效规则集里（说明规则台账与实现脱节）
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import RuleHit, SignoffRecord
from ..orchestration import run_case
from ..rules import production_rules, record_hits


def _evidence_rule_codes(signoff: SignoffRecord) -> list[str]:
    try:
        snapshot = json.loads(signoff.clue_snapshot or "{}")
    except json.JSONDecodeError:
        return []
    return [
        ref.get("rule_id") for ref in (snapshot.get("evidence_refs") or [])
        if ref.get("rule_id")
    ]


def run_shadow(
    session: Session,
    case: dict[str, Any],
    *,
    case_id: str | None = None,
) -> dict[str, Any]:
    """跑一次影子：记录命中 → 与人工签核结论比对。"""
    result = run_case(dict(case), session=session)
    case_id = case_id or result.case_id
    hits = record_hits(session, case_id, list(result.clues), shadow=True)
    hit_codes = {hit.rule_code for hit in hits}

    signoffs = session.scalars(
        select(SignoffRecord).where(SignoffRecord.case_id == case_id)
    ).all()
    production = production_rules(session)

    false_positive: list[dict[str, Any]] = []
    false_negative: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []

    for signoff in signoffs:
        reviewed = set(_evidence_rule_codes(signoff))
        if signoff.conclusion == "reject":
            # 人工驳回 → 规则命中却不被认可 = 误报候选
            for code in sorted(hit_codes & reviewed):
                false_positive.append({
                    "rule_code": code, "case_id": case_id,
                    "role": signoff.role, "reason": signoff.reason,
                })
        elif signoff.conclusion == "agree":
            # 人工认可 → 规则却没命中 = 漏报候选
            for code in sorted(reviewed - hit_codes):
                false_negative.append({
                    "rule_code": code, "case_id": case_id,
                    "role": signoff.role, "reason": signoff.reason,
                })

    for code in sorted(hit_codes):
        if code not in production:
            unsupported.append({
                "rule_code": code, "case_id": case_id,
                "detail": "线索的规则号不在生效规则集里（规则台账与实现脱节）",
            })

    return {
        "case_id": case_id,
        "shadow": True,
        "hit_rules": sorted(hit_codes),
        "false_positive": false_positive,
        "false_negative": false_negative,
        "unsupported_clues": unsupported,
        "status": result.status,
        "signoffs": len(signoffs),
        "note": "影子运行只记录不干预：结论不进人工工作台",
    }


def shadow_summary(session: Session) -> dict[str, Any]:
    """影子运行汇总：命中分布与差异统计。"""
    hits = session.scalars(select(RuleHit)).all()
    shadow_hits = [h for h in hits if h.shadow]
    distribution: dict[str, int] = {}
    for hit in shadow_hits:
        distribution[hit.rule_code] = distribution.get(hit.rule_code, 0) + 1
    return {
        "shadow_hit_count": len(shadow_hits),
        "hit_distribution": dict(sorted(distribution.items(), key=lambda kv: -kv[1])),
        "note": "命中分布用于 FR-RULE-06 的规则迭代输入",
    }
