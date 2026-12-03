"""规则命中分布与疑似误报清单（增量 1.13，FR-RULE-06）。

对应 PRD 6.4 FR-RULE-06：系统应输出**规则命中分布**与**疑似误报规则清单**
（人工签核驳回率超阈值的规则），作为规则迭代输入。

驳回率的口径：某条规则在人工签核中被**驳回**的次数 ÷ 该规则被签核涉及的总次数。
样本量太小的规则不进入清单（否则一条驳回就是 100% 驳回率），
清单里必须写清分子分母，不能只给一个百分比。
"""

from __future__ import annotations

import json
from typing import Any

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import RuleHit, SignoffRecord

# 归不到规则号的记录单列一行（R10-S7），不与真实规则号混在一起
UNATTRIBUTED = "未归号"


def record_hits(
    session: Session,
    case_id: str,
    clues: list[dict[str, Any]],
    *,
    shadow: bool = False,
    origin: str = "rule",
) -> list[RuleHit]:
    """记录规则命中（影子模式只记录不干预，PRD 12.6 E3）。

    **幂等**（R8-B4）：同一件重跑不会让命中数翻倍——按唯一键查重后更新，
    而不是无脑插入。
    """
    hits: list[RuleHit] = []
    for clue in clues:
        rule_code = clue.get("rule_code")
        if not rule_code:
            continue
        hit = session.scalars(
            select(RuleHit).where(
                RuleHit.case_id == case_id,
                RuleHit.rule_code == rule_code,
                RuleHit.subject_type == clue.get("subject_type"),
                RuleHit.subject_ref == clue.get("subject_ref"),
                RuleHit.origin == origin,
            )
        ).first()
        if hit is None:
            hit = RuleHit(
                case_id=case_id, rule_code=rule_code,
                subject_type=clue.get("subject_type"),
                subject_ref=clue.get("subject_ref"),
                category=clue.get("category"),
                origin=origin, shadow=shadow,
            )
            session.add(hit)
        else:
            hit.shadow = hit.shadow or shadow
            hit.category = clue.get("category") or hit.category
        hits.append(hit)
    session.flush()
    return hits


def record_human_finding(
    session: Session,
    case_id: str,
    *,
    rule_code: str,
    subject_type: str,
    subject_ref: str,
    category: str | None = None,
) -> RuleHit:
    """人工另外发现的问题（规则没报 = 漏报的证据来源，R8-B4）。"""
    return record_hits(
        session, case_id,
        [{"rule_code": rule_code, "subject_type": subject_type,
          "subject_ref": subject_ref, "category": category}],
        origin="human",
    )[0]


def record_clue_outcomes(
    session: Session,
    case_id: str,
    *,
    clues: list[dict[str, Any]],
    role: str,
    actor: str,
    outcome: str,
    covers: list[str] | None = None,
    note: str | None = None,
) -> int:
    """把"按闸门签的核"落到**单条线索**上（ClueOutcome）。

    `covers` 缺省表示该闸门全部线索；签核人声明了子集时只记子集。
    """
    from ..models import ClueOutcome

    targets = clues if not covers else [
        c for c in clues if f"{c.get('subject_type')}:{c.get('subject_ref')}" in covers
    ]
    count = 0
    for clue in targets:
        subject_ref = f"{clue.get('subject_type')}:{clue.get('subject_ref')}"
        exists = session.scalars(
            select(ClueOutcome).where(
                ClueOutcome.case_id == case_id,
                ClueOutcome.subject_ref == subject_ref,
                ClueOutcome.role == role,
            )
        ).first()
        if exists is not None:
            continue
        session.add(ClueOutcome(
            case_id=case_id, subject_ref=subject_ref,
            rule_code=clue.get("rule_code"), category=clue.get("category"),
            role=role, actor=actor, outcome=outcome, note=note,
            created_at=datetime.now(),
        ))
        count += 1
    session.flush()
    return count


def clue_outcomes(session: Session, case_id: str) -> list[dict[str, Any]]:
    from ..models import ClueOutcome

    rows = session.scalars(
        select(ClueOutcome).where(ClueOutcome.case_id == case_id)
        .order_by(ClueOutcome.id)
    ).all()
    return [
        {"subject_ref": row.subject_ref, "rule_code": row.rule_code,
         "category": row.category, "role": row.role, "actor": row.actor,
         "outcome": row.outcome, "note": row.note}
        for row in rows
    ]


def hit_distribution(session: Session, *, origin: str | None = None) -> dict[str, dict[str, int]]:
    """规则命中分布（按规则号计数，可区分规则命中与人工发现）。"""
    stmt = select(RuleHit)
    if origin:
        stmt = stmt.where(RuleHit.origin == origin)
    hits = session.scalars(stmt).all()
    out: dict[str, dict[str, int]] = {}
    for hit in hits:
        item = out.setdefault(hit.rule_code, {"hits": 0, "shadow_hits": 0, "subjects": 0})
        item["hits"] += 1
        item["subjects"] += 1
        if hit.shadow:
            item["shadow_hits"] += 1
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["hits"]))


def signoff_outcomes(session: Session) -> dict[str, dict[str, int]]:
    """人工签核结论按规则号统计（agree / reject）。"""
    out: dict[str, dict[str, int]] = {}
    for row in session.scalars(select(SignoffRecord)).all():
        try:
            snapshot = json.loads(row.clue_snapshot or "{}")
        except json.JSONDecodeError:
            continue
        for ref in snapshot.get("evidence_refs") or []:
            rule_code = ref.get("rule_id")
            if not rule_code:
                continue
            item = out.setdefault(rule_code, {"agree": 0, "reject": 0, "escalate": 0})
            item[row.conclusion if row.conclusion in item else "escalate"] += 1
    return out


def suspected_false_positives(
    session: Session,
    *,
    threshold: float = 0.3,
    min_samples: int = 3,
) -> list[dict[str, Any]]:
    """疑似误报规则清单（驳回率超阈值）。

    样本量不足的规则不进清单，但会在 `insufficient_samples` 里列出，
    免得"没进清单"被误读成"驳回率低"。
    """
    outcomes = signoff_outcomes(session)
    suspicious: list[dict[str, Any]] = []
    insufficient: list[dict[str, Any]] = []
    for rule_code, counts in sorted(outcomes.items()):
        total = counts["agree"] + counts["reject"]
        if total < min_samples:
            insufficient.append({"rule_code": rule_code, "total": total, **counts})
            continue
        rate = counts["reject"] / total
        if rate > threshold:
            suspicious.append({
                "rule_code": rule_code,
                "reject_rate": round(rate, 4),
                "reject": counts["reject"],
                "agree": counts["agree"],
                "total": total,
                "threshold": threshold,
            })
    return sorted(suspicious, key=lambda item: -item["reject_rate"])


def rule_iteration_board(session: Session) -> dict[str, Any]:
    """规则迭代看板（FR-APPEAL-05）。

    与 FR-RULE-06 的误报清单**共享数据口径**：同一批规则命中与人工处置，
    一边看"驳回率超阈值"，一边看"申诉结论如何"。

    输出按规则号一行：影子命中数、申诉数、撤销 / 维持 / 修正规则分布、
    驳回率、是否疑似误报。
    """
    from ..models import AppealRecord, CaseRecord, ClueOutcome

    hits = session.scalars(select(RuleHit)).all()
    outcomes = session.scalars(select(ClueOutcome)).all()
    appeals = session.scalars(select(AppealRecord)).all()

    board: dict[str, dict[str, Any]] = {}

    def _row(code: str) -> dict[str, Any]:
        return board.setdefault(code, {
            "rule_code": code, "hits": 0, "shadow_hits": 0, "agreed": 0,
            "rejected": 0, "appeals": 0, "appeals_upheld": 0,
            "appeals_withdrawn": 0, "appeals_rule_fix": 0,
        })

    for hit in hits:
        row = _row(hit.rule_code)
        row["hits"] += 1
        if hit.shadow:
            row["shadow_hits"] += 1
    for outcome in outcomes:
        row = _row(outcome.rule_code or UNATTRIBUTED)
        if outcome.outcome == "reject":
            row["rejected"] += 1
        else:
            row["agreed"] += 1
    # 申诉归集按**规则号**（R10-S7）：此前取 clue_id 的最后一段 —— 那是**主体号**
    # （如 "L1"），申诉记到幻影行上，真实规则行 appeals 恒为 0。
    # 现在用「案件 + 主体号」回查人工处置记录里的规则号；查不到的单列"未归号"。
    rule_by_subject: dict[tuple[str, str], str] = {
        (outcome.case_id, outcome.subject_ref or ""): outcome.rule_code
        for outcome in outcomes
        if outcome.rule_code
    }
    # 再补一层：**案件卷宗快照**（受理时固化的 evidence_refs）。
    # 只靠 ClueOutcome 的话，没跑过影子运行的案件上申诉仍然归不到规则号
    # （ClueOutcome 只有影子运行会写，R11-S-8'）。
    for record in session.scalars(select(CaseRecord)).all():
        try:
            handoff = json.loads(record.handoff_json or "{}")
        except (TypeError, ValueError):
            continue
        for ref in handoff.get("evidence_refs") or []:
            key = (record.case_id,
                   f"{ref.get('subject_type')}:{ref.get('subject_ref')}")
            if ref.get("rule_id") and key not in rule_by_subject:
                rule_by_subject[key] = ref["rule_id"]
    for appeal in appeals:
        # **键必须是完整的 clue_id**（"fee_line:L1"）：写入侧存的就是复合键
        # （`record_clue_outcomes` 用 f"{subject_type}:{subject_ref}"），
        # 查询侧此前 split(":")[-1] 取到的是主体号（"L1"）→ 格式不匹配 → 恒 miss，
        # 申诉全部落进"未归号"行（R11-S-8'：R10-S-7 的修复实际无效）。
        code = rule_by_subject.get((appeal.case_id, appeal.clue_id or "")) or UNATTRIBUTED
        row = _row(code)
        row["appeals"] += 1
        if appeal.decision == "撤销线索":
            row["appeals_withdrawn"] += 1
        elif appeal.decision == "维持":
            row["appeals_upheld"] += 1
        elif appeal.decision == "修正规则":
            row["appeals_rule_fix"] += 1

    for row in board.values():
        reviewed = row["agreed"] + row["rejected"]
        row["reject_rate"] = round(row["rejected"] / reviewed, 4) if reviewed else None
        row["suspected_false_positive"] = bool(
            row["reject_rate"] is not None and row["reject_rate"] > 0.3
            and reviewed >= 3
        )
    return {
        "rules": sorted(board.values(), key=lambda r: (-r["hits"], r["rule_code"])),
        "note": "与 FR-RULE-06 的疑似误报清单共享口径（同一批命中与人工处置）",
    }
