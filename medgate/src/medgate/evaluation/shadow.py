"""影子运行（增量 1.14；第 8 轮评审修订版）。

对应 PRD 12.6 E3、9.5 S9、FR-RULE-06。

**影子运行 = 只记录不干预**：判定照常跑并记录命中，但结论不进人工工作台，
只与人工处置比对，产出误报 / 漏报报告，作为规则迭代输入。

第 8 轮评审（R8-B4）指出这三个指标原本**都没有发现力**，本版改法：

  误报   人工在**单条线索**上判"不该报"（`ClueOutcome.outcome=reject`），
         而该线索确实是某条规则命中的。
         此前按"整闸门驳回"推定，且驳回集与命中集同源。
  漏报   人工另外发现了问题（`origin=human` 的命中记录），而没有任何规则报它。
         此前用"签核全集 − 命中"计算，两个集合同源 → **恒为空**。
  无依据 命中的规则号在**规则号注册表**里查不到（台账与实现脱节）。
         此前拿"生产规则集（候选规则号）"比对，两套编号永不相交 → **恒为全部命中**。

命中记录改为**幂等写入**：同一件重跑不能让 FR-RULE-06 的分布翻倍。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ClueOutcome, RuleHit, SignoffRecord
from ..orchestration import run_case
from ..rules import production_rules, record_clue_outcomes, record_hits
from ..rules.registry import registered_codes


def run_shadow(
    session: Session,
    case: dict[str, Any],
    *,
    case_id: str | None = None,
    day=None,
) -> dict[str, Any]:
    """跑一次影子：记录命中 → 与人工处置比对。"""
    result = run_case(dict(case), session=session)
    case_id = case_id or result.case_id
    hits = record_hits(session, case_id, list(result.clues), shadow=True)
    hit_refs = {
        f"{hit.subject_type}:{hit.subject_ref}": hit.rule_code for hit in hits
    }

    signoffs = session.scalars(
        select(SignoffRecord).where(SignoffRecord.case_id == case_id)
        .order_by(SignoffRecord.id)
    ).all()
    # 把"按闸门签的核"展开成"按线索的处置"（没有明细时按闸门全集记一次）
    if signoffs:
        for row in signoffs:
            if row.gate == "cross":
                continue
            covers = _covers_of(row)
            record_clue_outcomes(
                session, case_id,
                clues=_clues_of_gate(result, row.gate),
                role=row.role, actor=row.actor,
                outcome="reject" if row.conclusion == "reject" else "agree",
                covers=covers, note=row.reason,
            )

    outcomes = session.scalars(
        select(ClueOutcome).where(ClueOutcome.case_id == case_id)
        .order_by(ClueOutcome.id)
    ).all()
    human_findings = session.scalars(
        select(RuleHit).where(RuleHit.case_id == case_id, RuleHit.origin == "human")
    ).all()
    known = registered_codes(session, day) if day is not None else _all_registered(session)
    production = production_rules(session, day)

    false_positive = [
        {
            "rule_code": row.rule_code,
            "subject_ref": row.subject_ref,
            "role": row.role,
            "actor": row.actor,
            "reason": row.note,
        }
        for row in outcomes
        if row.outcome == "reject" and row.subject_ref in hit_refs
        and row.rule_code == hit_refs[row.subject_ref]
    ]
    rejected_refs = {row.subject_ref for row in outcomes if row.outcome == "reject"}
    false_negative = [
        {
            "rule_code": hit.rule_code,
            "subject_ref": f"{hit.subject_type}:{hit.subject_ref}",
            "detail": "人工发现的该问题没有任何规则命中",
        }
        for hit in human_findings
        if f"{hit.subject_type}:{hit.subject_ref}" not in rejected_refs
    ]
    if not known:
        # 注册表是空的 —— 无法证明任何依据编号可回放解析，必须说出来而不是"没有异常"
        unsupported = [{
            "rule_code": None,
            "subject_ref": None,
            "detail": "规则号注册表未导入，命中线索的依据编号无法解析（历史卷宗悬空）",
        }]
    else:
        unsupported = [
            {
                "rule_code": row.rule_code,
                "subject_ref": row.subject_ref,
                "detail": "命中的规则号未在规则号注册表中登记（历史依据编号悬空）",
            }
            for row in outcomes
            if row.rule_code and row.rule_code not in known
        ]
    unreleased = [
        {"rule_code": code, "detail": "规则号已登记但没有生效发布，仅在影子期可见"}
        for code in sorted({hit.rule_code for hit in hits})
        if not any(entry.get("rule_code") == code for entry in production.values())
    ]

    return {
        "case_id": case_id,
        "shadow": True,
        "hit_rules": sorted({hit.rule_code for hit in hits}),
        "hit_count": len(hits),
        "false_positive": false_positive,
        "false_negative": false_negative,
        "registry_loaded": bool(known),
        "unsupported_clues": unsupported,
        "unreleased_rules": unreleased,
        "status": result.status,
        "signoffs": len(signoffs),
        "clue_outcomes": len(outcomes),
        "note": "影子运行只记录不干预：结论不进人工工作台",
    }


def _covers_of(row: SignoffRecord) -> list[str] | None:
    import json

    if not row.covers_json:
        return None
    try:
        values = json.loads(row.covers_json)
    except json.JSONDecodeError:
        return None
    return list(values) if values else None


def _clues_of_gate(result, gate: str) -> list[dict[str, Any]]:
    wanted = {"cost": ("fee_line",), "drug": ("prescription", "drug_pair")}.get(gate, ())
    return [c for c in result.clues if c.get("subject_type") in wanted]


def _all_registered(session: Session) -> set[str]:
    from ..models import RuleCodeRegistry

    return {row.code for row in session.scalars(select(RuleCodeRegistry)).all()}


def shadow_summary(session: Session) -> dict[str, Any]:
    """影子运行汇总：命中分布与差异统计（区分规则命中与人工发现）。"""
    hits = session.scalars(select(RuleHit)).all()
    shadow_hits = [h for h in hits if h.shadow]
    distribution: dict[str, dict[str, int]] = {}
    for hit in shadow_hits:
        item = distribution.setdefault(hit.rule_code, {"rule": 0, "human": 0})
        item["human" if hit.origin == "human" else "rule"] += 1
    return {
        "shadow_hit_count": len(shadow_hits),
        "rule_origin_count": sum(1 for h in shadow_hits if h.origin == "rule"),
        "human_origin_count": sum(1 for h in shadow_hits if h.origin == "human"),
        "hit_distribution": dict(sorted(distribution.items(), key=lambda kv: -sum(kv[1].values()))),
        "note": "命中分布用于 FR-RULE-06 的规则迭代输入；rule / human 分列才不会把人工发现算成规则命中",
    }
