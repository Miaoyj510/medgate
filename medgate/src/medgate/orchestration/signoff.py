"""双岗签核与留痕（增量 1.11）。

对应 PRD 6.6 FR-GATE-01~07、8.5 状态机、8.7 硬阻断、11.5 留痕审计。

三条硬纪律：

  1. **双岗齐备才能归档**（HB-6）：费用侧线索由医保办签核、用药侧线索由药师签核，
     同一角色不得签另一侧（HB-9）。任一岗未签 → 状态停在 G1_PENDING，
     `can_archive()` 返回不允许。
  2. **签核记录六要素齐备**（HB-11 / FR-GATE-03）：签核人、角色、时间、结论、
     理由、**所依据的线索集合版本快照**。缺任一项 → 拒绝签核（写入前校验），
     不接受"先签了再说"。
  3. **驳回即整件挂起**（PRD 8.5 G1_REJECTED）：一方驳回，另一方的待办同步失效；
     升级（escalate）也**不放行**（DG-9）。

留痕：每次签核/驳回/升级都写一条审计事件（PRD 8.11），
签核记录与审计事件**只追加、不修改**（PRD 11.5）。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..codes import (
    EVENT_HUMAN_ESCALATED,
    EVENT_HUMAN_REJECTED,
    EVENT_HUMAN_SIGNED,
    HB_SIGNOFF_FIELDS,
    HB_SIGNOFF_ROLE,
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
    SIGNOFF_AGREE,
    SIGNOFF_ESCALATE,
    SIGNOFF_REJECT,
)
from ..models import (
    CASE_G1_BOTH_SIGNED,
    CASE_G1_COST_SIGNED,
    CASE_G1_DRUG_SIGNED,
    CASE_G1_PENDING,
    CASE_G1_REJECTED,
    CASE_REVIEWING,
    GATE_COST,
    GATE_DRUG,
    AuditEvent,
    CaseRecord,
    SignoffRecord,
)

# 闸门 → 必须由哪个角色签核（FR-GATE-01）
GATE_ROLE = {
    GATE_COST: ROLE_COST_REVIEWER,
    GATE_DRUG: ROLE_CLINICAL_PHARMACIST,
}

_SIGNED_EVENT = {
    SIGNOFF_AGREE: EVENT_HUMAN_SIGNED,
    SIGNOFF_REJECT: EVENT_HUMAN_REJECTED,
    SIGNOFF_ESCALATE: EVENT_HUMAN_ESCALATED,
}


def _now() -> datetime:
    return datetime.now()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _audit(session: Session, case_id: str, event_type: str, payload: dict[str, Any]) -> AuditEvent:
    event = AuditEvent(
        case_id=case_id, event_type=event_type,
        payload_json=_dump(payload), created_at=_now(),
    )
    session.add(event)
    return event


def open_case(session: Session, case_result, raw_case: dict[str, Any] | None = None) -> CaseRecord:
    """受理一个编排结果，建立案件记录与 handoff 快照。

    案件进入 **G1_PENDING**（等待双岗签核）；没有需要人工闸门时停在 REVIEWING。
    """
    version = case_result.version_key or {}
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_result.case_id)
    ).first()
    if record is None:
        record = CaseRecord(case_id=case_result.case_id, created_at=_now())
        session.add(record)
    record.region = version.get("region")
    record.catalog_version = version.get("catalog_version")
    record.version_triple = version.get("catalog_version") and (
        f"{version.get('catalog_effective_from')}~{version.get('catalog_effective_to')}"
        f"@{version.get('catalog_version')}"
    )
    record.handoff_json = _dump(case_result.handoff)
    if raw_case is not None:
        # 原始记录要固化：证据包第一层与案件回放都靠它（FR-GATE-04）
        record.raw_json = _dump(raw_case)
    record.coverage_json = _dump(case_result.coverage)
    record.audit_ref = case_result.audit_ref
    record.updated_at = _now()
    if not record.status or record.status == CASE_REVIEWING:
        # 新建时 status 属性尚未落库（列默认值在 INSERT 时才生效），要用属性判断
        record.status = CASE_G1_PENDING if case_result.gate_requirements else CASE_REVIEWING
    session.flush()
    _audit(session, record.case_id, "case.opened", {
        "status": record.status,
        "audit_ref": record.audit_ref,
        "gate_requirements": [g for g in case_result.gate_requirements],
        "conflict_count": len(case_result.conflicts),
    })
    session.flush()
    return record


def _required_roles(record: CaseRecord) -> dict[str, str]:
    """该案件需要哪几个闸门、各由谁签（来自 handoff 的 gate_requirements）。"""
    try:
        handoff = json.loads(record.handoff_json or "{}")
    except json.JSONDecodeError:
        return {}
    out: dict[str, str] = {}
    for item in handoff.get("gate_requirements") or []:
        gate = item.get("gate")
        role = item.get("role")
        # 只收"可单独签核"的闸门；cross 是双岗共同判断，不是一张签核单
        if gate in GATE_ROLE and role:
            out[gate] = role
    return out


def _clue_snapshot(record: CaseRecord) -> dict[str, Any]:
    """所依据的线索集合版本快照（签核记录六要素之一）。"""
    try:
        handoff = json.loads(record.handoff_json or "{}")
    except json.JSONDecodeError:
        handoff = {}
    return {
        "clue_ids": list(handoff.get("clue_ids") or []),
        "version_key": handoff.get("version_key") or {},
        "evidence_refs": handoff.get("evidence_refs") or [],
    }


def sign(
    session: Session,
    case_id: str,
    *,
    gate: str,
    role: str,
    actor: str,
    conclusion: str,
    reason: str,
    clue_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """签核一个闸门。

    返回 {"ok": bool, "status": ..., "reason": ..., "hard_block": ...}。
    任一硬阻断（HB-9 角色不符 / HB-11 六要素不齐）→ 拒绝签核并写审计事件。
    """
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "status": "", "reason": f"案件 {case_id} 不存在",
                "hard_block": None}

    required = _required_roles(record)
    expected_role = required.get(gate) or GATE_ROLE.get(gate)
    if expected_role and role != expected_role:
        # HB-9：签核人角色与闸门要求不符（含代签）
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "role": role, "expected_role": expected_role,
            "actor": actor, "hard_block": HB_SIGNOFF_ROLE,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": f"该闸门须由「{expected_role}」签核，本次签核角色为「{role}」",
                "hard_block": HB_SIGNOFF_ROLE}

    # 所依据的线索集合版本快照：未显式传入时取案件 handoff 里的那一版
    snapshot = clue_snapshot or _clue_snapshot(record)
    missing = [f for f, v in (("签核人", actor), ("角色", role), ("结论", conclusion),
                              ("理由", reason)) if not v]
    if not snapshot:
        missing.append("所依据的线索集合版本快照")
    if missing:
        # HB-11：六要素不齐 → 不接受签核
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "actor": actor, "missing": missing,
            "hard_block": HB_SIGNOFF_FIELDS,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": "签核记录六要素不齐：" + "、".join(missing),
                "hard_block": HB_SIGNOFF_FIELDS}

    existing = session.scalars(
        select(SignoffRecord).where(
            SignoffRecord.case_id == case_id,
            SignoffRecord.gate == gate,
            SignoffRecord.role == role,
        )
    ).first()
    if existing is not None:
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "role": role, "actor": actor,
            "reason": "该闸门已签核，签核记录不可修改（追加写）",
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": "该闸门已签核，签核记录只追加不可改", "hard_block": None}

    session.add(SignoffRecord(
        case_id=case_id, gate=gate, role=role, actor=actor,
        conclusion=conclusion, reason=reason,
        clue_snapshot=_dump(snapshot), version_triple=record.version_triple,
        created_at=_now(),
    ))
    record.updated_at = _now()

    if conclusion == SIGNOFF_REJECT:
        record.status = CASE_G1_REJECTED           # 整件挂起（PRD 8.5）
    elif conclusion == SIGNOFF_ESCALATE:
        record.status = CASE_G1_PENDING             # 升级但**不放行**（DG-9）
    else:
        signed_gates = {
            row.gate for row in session.scalars(
                select(SignoffRecord).where(SignoffRecord.case_id == case_id)
            ).all()
        }
        signed_gates.add(gate)
        if GATE_COST in signed_gates and GATE_DRUG in signed_gates:
            record.status = CASE_G1_BOTH_SIGNED
        elif gate == GATE_COST:
            record.status = CASE_G1_COST_SIGNED
        elif gate == GATE_DRUG:
            record.status = CASE_G1_DRUG_SIGNED
        else:
            record.status = CASE_G1_PENDING

    _audit(session, case_id, _SIGNED_EVENT.get(conclusion, EVENT_HUMAN_SIGNED), {
        "gate": gate, "role": role, "actor": actor, "result": conclusion,
        "status": record.status, "reason": reason,
    })
    session.flush()
    return {"ok": True, "status": record.status, "reason": "", "hard_block": None}


def case_status(session: Session, case_id: str) -> dict[str, Any]:
    """案件当前状态、双岗签核情况与待办。"""
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"found": False, "status": "", "signed": {}, "pending": [], "archivable": False}
    signoffs = session.scalars(
        select(SignoffRecord).where(SignoffRecord.case_id == case_id).order_by(SignoffRecord.id)
    ).all()
    signed = {row.gate: row.role for row in signoffs}
    required = _required_roles(record)
    pending = [
        {"gate": gate, "role": role}
        for gate, role in required.items()
        if gate not in signed
    ]
    archive = can_archive(session, case_id)
    return {
        "found": True,
        "status": record.status,
        "version_triple": record.version_triple,
        "audit_ref": record.audit_ref,
        "signed": signed,
        "required": required,
        "pending": pending,
        "signoffs": [
            {
                "gate": row.gate, "role": row.role, "actor": row.actor,
                "conclusion": row.conclusion, "reason": row.reason,
                "clue_snapshot": row.clue_snapshot,
                "version_triple": row.version_triple,
                "created_at": row.created_at.isoformat(),
            }
            for row in signoffs
        ],
        "archivable": archive["allowed"],
        "archive_block_reason": archive["reason"],
    }


def can_archive(session: Session, case_id: str) -> dict[str, Any]:
    """归档前校验（HB-6 + HB-11 + FR-GATE-06）。"""
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"allowed": False, "reason": f"案件 {case_id} 不存在", "hard_block": None}
    signoffs = session.scalars(
        select(SignoffRecord).where(SignoffRecord.case_id == case_id)
    ).all()
    required = _required_roles(record)
    signed_gates = {row.gate for row in signoffs}
    missing_gates = [gate for gate in required if gate not in signed_gates]
    if missing_gates:
        return {
            "allowed": False,
            "reason": "双岗签核未齐备：" + "、".join(missing_gates) + "（HB-6）",
            "hard_block": "HB-6",
        }
    incomplete = [
        row.gate for row in signoffs
        if not (row.actor and row.role and row.conclusion and row.reason and row.clue_snapshot)
    ]
    if incomplete:
        return {
            "allowed": False,
            "reason": "签核记录六要素不齐：" + "、".join(incomplete) + "（HB-11）",
            "hard_block": "HB-11",
        }
    return {"allowed": True, "reason": "", "hard_block": None}


def escalate(session: Session, case_id: str, *, actor: str, role: str, reason: str) -> dict[str, Any]:
    """签核超时 / 无资格时的升级（FR-GATE-05 / DG-9）：升级但**不放行**。"""
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在"}
    record.updated_at = _now()
    _audit(session, case_id, EVENT_HUMAN_ESCALATED, {
        "actor": actor, "role": role, "reason": reason, "status": record.status,
        "note": "升级不放行（DG-9）",
    })
    session.flush()
    return {"ok": True, "status": record.status, "reason": reason}


def audit_trail(session: Session, case_id: str) -> list[dict[str, Any]]:
    """审计轨迹（PRD FR-GATE-04：按任意时点重建签核轨迹）。"""
    rows = session.scalars(
        select(AuditEvent).where(AuditEvent.case_id == case_id).order_by(AuditEvent.id)
    ).all()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row.payload_json or "{}")
        except json.JSONDecodeError:
            payload = {}
        out.append({
            "event": row.event_type,
            "at": row.created_at.isoformat(),
            "payload": payload,
        })
    return out
