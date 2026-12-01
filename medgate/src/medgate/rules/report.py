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
