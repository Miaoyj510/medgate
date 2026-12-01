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

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import RuleHit, SignoffRecord


def record_hits(
    session: Session,
    case_id: str,
    clues: list[dict[str, Any]],
    *,
    shadow: bool = False,
) -> list[RuleHit]:
    """记录规则命中（影子模式只记录不干预，PRD 12.6 E3）。"""
    hits: list[RuleHit] = []
    for clue in clues:
        rule_code = clue.get("rule_code")
        if not rule_code:
            continue
        hit = RuleHit(
            case_id=case_id, rule_code=rule_code,
            subject_type=clue.get("subject_type"),
            subject_ref=clue.get("subject_ref"),
            shadow=shadow,
        )
        session.add(hit)
        hits.append(hit)
    session.flush()
    return hits


def hit_distribution(session: Session) -> dict[str, dict[str, int]]:
    """规则命中分布（按规则号计数）。"""
    hits = session.scalars(select(RuleHit)).all()
    out: dict[str, dict[str, int]] = {}
    for hit in hits:
        item = out.setdefault(hit.rule_code, {"hits": 0, "shadow_hits": 0})
        item["hits"] += 1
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
