"""申诉复核与证据包（增量 1.12）。

对应 PRD 6.5 FR-APPEAL-01~05、8.9 申诉回环（A1~A7）、8.7 HB-7 / HB-10。

回环七步与本模块的对应：

  A1 医师/科室对指定线索发起申诉（强制理由与期望处置） → `submit_appeal`
  A2 召回申诉时点快照（禁止用最新版重算，HB-10）        → `_recall_snapshot`
  A3 组装六层证据包（六层缺一不可，FR-APPEAL-03）        → `build_evidence_pack`
  A4 药师/医保办复议签核（按线索类型定角色）              → `decide_appeal`
  A5 分类结论：维持 / 撤销线索 / 修正规则 / 升级人工       → `decide_appeal`
  A6 「修正规则」→ 走 FR-RULE-02 人工复核，不自动发布      → 只登记，不发布
  A7 申诉记录回写卷宗（追加写）                          → 审计事件

三条硬纪律：

  1. **申诉锚定到 clue_id**，不针对整件（FR-APPEAL-01）。
  2. **以快照为准**：快照不可用 → 降级为「依据不可复现」转人工，
     **不得以最新版重算**（HB-10 / DG-8）。
  3. **证据包六层不齐 → 不得进入复议**（HB-7）。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..codes import (
    APPEAL_CLUE_WITHDRAWN,
    APPEAL_ESCALATE_MANUAL,
    APPEAL_RULE_FIX,
    APPEAL_UPHELD,
    EVENT_APPEAL_DECIDED,
    EVENT_APPEAL_PACKET,
    EVENT_APPEAL_SUBMITTED,
    HB_PACKET_INCOMPLETE,
    HB_SNAPSHOT_UNAVAILABLE,
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
)
from ..models import (
    APPEAL_DECIDED,
    APPEAL_PACKET_READY,
    APPEAL_REPLAY_UNAVAILABLE,
    APPEAL_SUBMITTED,
    CASE_APPEALED,
    CASE_APPEAL_PACKET,
    CASE_G1_SIGNED_OVERRIDE,
    CASE_G2_UPHELD,
    CASE_G2_PENDING,
    CASE_RULE_FIX,
    EVIDENCE_LAYERS,
    LAYER_CATALOG,
    LAYER_CHAIN,
    LAYER_CODING,
    LAYER_RAW,
    LAYER_RULE,
    LAYER_SIGNOFF,
    AppealRecord,
    AppealSnapshot,
    AuditEvent,
    CaseRecord,
    EvidencePack,
    SignoffRecord,
)

# 结论 → 案件状态
DECISION_STATUS = {
    APPEAL_UPHELD: CASE_G2_UPHELD,
    APPEAL_CLUE_WITHDRAWN: CASE_G1_SIGNED_OVERRIDE,
    APPEAL_RULE_FIX: CASE_RULE_FIX,
    APPEAL_ESCALATE_MANUAL: CASE_G2_PENDING,
}

# 线索主体类型 → 复议签核角色（PRD 8.9 A4：按线索类型确定签核角色）
SUBJECT_ROLE = {
    "fee_line": ROLE_COST_REVIEWER,
    "prescription": ROLE_CLINICAL_PHARMACIST,
    "drug_pair": ROLE_CLINICAL_PHARMACIST,
}


def _now() -> datetime:
    return datetime.now()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def submit_appeal(
    session: Session,
    *,
    case_id: str,
    clue_id: str,
    appellant_role: str,
    reason: str,
    expected_action: str,
) -> dict[str, Any]:
    """A1：发起申诉（锚定到具体线索，理由与期望处置强制填写）。"""
    if not reason or not expected_action:
        return {"ok": False, "reason": "申诉理由与期望处置为必填（FR-APPEAL-01）"}
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在"}
    appeal = AppealRecord(
        case_id=case_id, clue_id=clue_id, appellant_role=appellant_role,
        reason=reason, expected_action=expected_action,
        status=APPEAL_SUBMITTED, created_at=_now(),
    )
    session.add(appeal)
    record.status = CASE_APPEALED
    record.updated_at = _now()
    session.flush()
    session.add(AppealSnapshot(
        case_id=case_id,
        version_triple=record.version_triple,
        handoff_json=record.handoff_json,
        clues_json=None,
        signoffs_json=None,
        created_at=_now(),
    ))
    session.add(AuditEvent(
        case_id=case_id, event_type=EVENT_APPEAL_SUBMITTED,
        payload_json=_dump({"appeal_id": appeal.id, "clue_id": clue_id,
                             "appellant_role": appellant_role}),
        created_at=_now(),
    ))
    session.flush()
    return {"ok": True, "appeal_id": appeal.id, "status": appeal.status}


def _recall_snapshot(session: Session, case_id: str) -> tuple[AppealSnapshot | None, str]:
    """A2：召回申诉时点快照。快照不可用 → 依据不可复现（HB-10 / DG-8）。"""
    snapshot = session.scalars(
        select(AppealSnapshot).where(
            AppealSnapshot.case_id == case_id
        ).order_by(AppealSnapshot.id.desc())
    ).first()
    if snapshot is None:
        return None, "申诉时点快照不可用，依据不可复现（HB-10），转人工"
    return snapshot, ""


def build_evidence_pack(session: Session, appeal_id: int) -> dict[str, Any]:
    """A3：组装六层证据包。缺任一层 → 不齐 → 阻断（HB-7）。"""
    appeal = session.get(AppealRecord, appeal_id)
    if appeal is None:
        return {"ok": False, "reason": f"申诉 {appeal_id} 不存在"}
    snapshot, reason = _recall_snapshot(session, appeal.case_id)
    if snapshot is None:
        appeal.status = APPEAL_REPLAY_UNAVAILABLE
        session.flush()
        return {"ok": False, "reason": reason, "hard_block": HB_SNAPSHOT_UNAVAILABLE,
                "layers": {}, "missing_layers": list(EVIDENCE_LAYERS)}

    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == appeal.case_id)
    ).first()
    try:
        handoff = json.loads(snapshot.handoff_json or "{}")
    except json.JSONDecodeError:
        handoff = {}
    try:
        raw = json.loads((record.raw_json if record else "") or "{}")
    except json.JSONDecodeError:
        raw = {}

    signoffs = session.scalars(
        select(SignoffRecord).where(SignoffRecord.case_id == appeal.case_id)
        .order_by(SignoffRecord.id)
    ).all()

    evidence = {
        ref.get("subject_ref"): ref
        for ref in (handoff.get("evidence_refs") or [])
    }
    target = evidence.get(appeal.clue_id.split(":")[-1]) or {}

    layers: dict[str, Any] = {
        LAYER_RAW: {
            "lines": raw.get("lines", []),
            "prescriptions": raw.get("prescriptions", []),
        },
        LAYER_CODING: {
            "line": next(
                (row for row in raw.get("lines", [])
                 if f"fee_line:{row.get('line_ref')}" == appeal.clue_id), None),
        },
        LAYER_CATALOG: {
            "catalog_version": (handoff.get("version_key") or {}).get("catalog_version"),
            "version_triple": (handoff.get("version_key") or {}).get("catalog_version"),
        },
        LAYER_RULE: {
            "rule_id": target.get("rule_id"),
            "quote": target.get("quote"),
            "source_ref": target.get("source_ref"),
            "evidence_version": target.get("evidence_version"),
        },
        LAYER_CHAIN: {
            "clue_ids": handoff.get("clue_ids", []),
            "coverage_report": handoff.get("coverage_report", {}),
        },
        LAYER_SIGNOFF: [
            {"gate": row.gate, "role": row.role, "actor": row.actor,
             "conclusion": row.conclusion, "reason": row.reason,
             "at": row.created_at.isoformat()}
            for row in signoffs
        ],
    }

    missing: list[str] = []
    if not layers[LAYER_RAW]["lines"] and not layers[LAYER_RAW]["prescriptions"]:
        missing.append(LAYER_RAW)
    if not layers[LAYER_CODING]["line"]:
        missing.append(LAYER_CODING)
    if not layers[LAYER_CATALOG]["catalog_version"]:
        missing.append(LAYER_CATALOG)
    if not layers[LAYER_RULE]["rule_id"] or not layers[LAYER_RULE]["quote"]:
        missing.append(LAYER_RULE)
    if not layers[LAYER_CHAIN]["clue_ids"]:
        missing.append(LAYER_CHAIN)
    if not layers[LAYER_SIGNOFF]:
        missing.append(LAYER_SIGNOFF)

    pack = EvidencePack(
        appeal_id=appeal.id, case_id=appeal.case_id,
        layers_json=_dump(layers), missing_layers=",".join(missing) or None,
        complete=not missing, created_at=_now(),
    )
    session.add(pack)
    appeal.status = APPEAL_PACKET_READY if not missing else APPEAL_SUBMITTED
    if not missing:
        case = session.scalars(
            select(CaseRecord).where(CaseRecord.case_id == appeal.case_id)
        ).first()
        if case is not None:
            case.status = CASE_APPEAL_PACKET
            case.updated_at = _now()
    session.flush()
    session.add(  # 审计事件（PRD 8.11）
        AuditEvent(
            case_id=appeal.case_id, event_type=EVENT_APPEAL_PACKET,
            payload_json=_dump({"appeal_id": appeal.id, "complete": not missing,
                                 "missing_layers": missing}),
            created_at=_now(),
        )
    )
    session.flush()
    return {
        "ok": not missing,
        "pack_id": pack.id,
        "layers": layers,
        "missing_layers": missing,
        "hard_block": HB_PACKET_INCOMPLETE if missing else None,
        "reason": "" if not missing else "证据包六层不齐：" + "、".join(missing),
    }


def decide_appeal(
    session: Session,
    appeal_id: int,
    *,
    decision: str,
    decided_by: str,
    decided_role: str,
    reason: str,
) -> dict[str, Any]:
    """A4/A5：复议签核并分类结论。"""
    appeal = session.get(AppealRecord, appeal_id)
    if appeal is None:
        return {"ok": False, "reason": f"申诉 {appeal_id} 不存在"}
    if appeal.status == APPEAL_REPLAY_UNAVAILABLE:
        return {"ok": False, "reason": "依据不可复现（HB-10），只能由人工出结论"}
    if appeal.status != APPEAL_PACKET_READY:
        return {"ok": False, "reason": "证据包尚未就绪，不得进入复议（HB-7）",
                "hard_block": HB_PACKET_INCOMPLETE}
    if not reason:
        return {"ok": False, "reason": "复议结论必须附理由与依据（PRD 8.5）"}

    pack = session.scalars(
        select(EvidencePack).where(EvidencePack.appeal_id == appeal_id)
        .order_by(EvidencePack.id.desc())
    ).first()
    if pack is None or not pack.complete:
        missing = (pack.missing_layers if pack else "") or "、".join(EVIDENCE_LAYERS)
        return {"ok": False, "reason": f"证据包六层不齐（{missing}），不得进入复议（HB-7）",
                "hard_block": HB_PACKET_INCOMPLETE}

    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == appeal.case_id)
    ).first()
    if record is not None:
        record.status = DECISION_STATUS.get(decision, CASE_G2_PENDING)
        record.updated_at = _now()

    appeal.status = APPEAL_DECIDED
    appeal.decision = decision
    appeal.decided_by = decided_by
    appeal.decided_role = decided_role
    appeal.decision_reason = reason
    appeal.decided_at = _now()
    session.flush()
    session.add(
        AuditEvent(
            case_id=appeal.case_id, event_type=EVENT_APPEAL_DECIDED,
            payload_json=_dump({
                "appeal_id": appeal.id, "decision": decision,
                "decided_by": decided_by, "decided_role": decided_role,
                "reason": reason,
                "rule_fix_published": False,   # A6：修正规则不自动发布
            }),
            created_at=_now(),
        )
    )
    session.flush()
    return {"ok": True, "status": appeal.status, "decision": decision,
            "case_status": record.status if record else ""}


def appeal_status(session: Session, appeal_id: int) -> dict[str, Any]:
    """申诉当前状态与证据包齐备情况。"""
    appeal = session.get(AppealRecord, appeal_id)
    if appeal is None:
        return {"found": False}
    pack = session.scalars(
        select(EvidencePack).where(EvidencePack.appeal_id == appeal_id)
        .order_by(EvidencePack.id.desc())
    ).first()
    return {
        "found": True,
        "case_id": appeal.case_id,
        "clue_id": appeal.clue_id,
        "status": appeal.status,
        "decision": appeal.decision,
        "decision_reason": appeal.decision_reason,
        "packet_complete": bool(pack.complete) if pack else False,
        "missing_layers": (pack.missing_layers or "") if pack else "",
        "required_role": SUBJECT_ROLE.get(appeal.clue_id.split(":")[0], ""),
    }
