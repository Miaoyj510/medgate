"""双岗签核与留痕（增量 1.11；第 7 轮评审修订版）。

对应 PRD 6.6 FR-GATE-01~07、8.5 状态机、8.7 硬阻断、11.5 留痕审计。

第 7 轮评审指出的根因，这一版改在根上：

  R7-B1 **归档门形同虚设**：此前"有没有该侧线索"决定"要不要该侧签核"，
         于是①跨闸门冲突无人裁决也能归档 ②只有一侧线索时单岗签完即归档
         ③闸门执行失败的一侧因为没产出线索而自动免签。
         现在：归档**必须** cost + drug 两岗都签；跨闸门冲突必须双岗各签一次
         才算裁决；带降级标记的案件未经人工确认不得归档；
         并按 FR-GATE-06 校验证据引用的四要素齐备。
  R7-B2 **签核没有状态守卫**：申诉期间、驳回后仍可签核，且会改写状态。
         现在：G1_REJECTED / APPEALED / APPEAL_PACKET / G2_PENDING /
         ARCHIVING / ARCHIVED 状态下拒绝签核。
  R7-B3 **驳回 → 退回 → 重提整条路径不成立**：现在有轮次（round），
         `reopen_case()` 开新一轮，旧轮次签核保留但不参与归档判定；
         已签核的案件不得直接 `open_case` 覆盖卷宗。
  R7-B4 **"含代签"没实现**：此前只比对调用方自报的 role。
         现在签核人必须**在资格表里登记了该角色**（或由调用方注入 Principal），
         且**同一自然人不得签两岗**（FR-GATE-01）。

留痕：每次签核 / 驳回 / 升级 / 拒绝都写一条审计事件（PRD 8.11），
签核记录与审计事件**只追加、不修改**（PRD 11.5）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..codes import (
    EVENT_HUMAN_ESCALATED,
    EVENT_HUMAN_REJECTED,
    EVENT_HUMAN_SIGNED,
    HB_SIGNOFF_FIELDS,
    STATUS_BLOCKED,
    HB_SIGNOFF_ROLE,
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
    ROLE_RULE_MAINTAINER,
    SIGNOFF_AGREE,
    SIGNOFF_CONCLUSIONS,
    SIGNOFF_ESCALATE,
    SIGNOFF_REJECT,
)
from ..models import (
    CASE_APPEALED,
    CASE_APPEAL_PACKET,
    CASE_BLOCKED,
    CASE_ARCHIVED,
    CASE_ARCHIVING,
    CASE_G1_BOTH_SIGNED,
    CASE_G1_COST_SIGNED,
    CASE_G1_DRUG_SIGNED,
    CASE_G1_PENDING,
    CASE_G1_REJECTED,
    CASE_G1_SIGNED_OVERRIDE,
    CASE_G2_UPHELD,
    CASE_G2_PENDING,
    CASE_REVIEWING,
    GATE_COST,
    GATE_CROSS,
    GATE_DRUG,
    AuditEvent,
    CaseRecord,
    EvidencePack,
    Notification,
    SignerRegistry,
    SignoffRecord,
)

# 闸门 → 必须由哪个角色签核（FR-GATE-01）
GATE_ROLE = {
    GATE_COST: ROLE_COST_REVIEWER,
    GATE_DRUG: ROLE_CLINICAL_PHARMACIST,
}
# 跨闸门冲突由两个岗位**各签一次**才算裁决完成
CROSS_GATE = GATE_CROSS
CROSS_ROLES = (ROLE_COST_REVIEWER, ROLE_CLINICAL_PHARMACIST)

# 简化确认（R14-B1 / Q-1'' 裁决）：两侧都无判定项、双双免除签核的案件，
# 归档前必须由任一签核岗做一次**人工简化确认**。
# 记录走签核流（gate=confirm / conclusion=confirmed），回放与审计都看得见。
CONFIRM_GATE = "confirm"
CONFIRM_CONCLUSION = "confirmed"

# 禁止签核的状态（R7-B2）
_SIGN_FORBIDDEN_STATES = {
    CASE_BLOCKED: "硬阻断件（版本不可解析 / 版本声明冲突），不得进入签核",
    CASE_G1_REJECTED: "已驳回（整件挂起），须先退回医师修改后重提",
    CASE_APPEALED: "申诉期间原结论冻结",
    CASE_APPEAL_PACKET: "申诉复核中",
    CASE_G2_PENDING: "申诉待复议签核",
    CASE_ARCHIVING: "已进入归档",
    CASE_ARCHIVED: "已归档（不可再签）",
}

# 哪些签核结论**算作"这一侧已签"**：
#   · agree  = 认可线索；
#   · waived = 对侧声明"该侧无可判定内容"（R8-Q1 决策的显式出口）；
#   · escalate（升级但不放行，DG-9）与 reject（整件挂起）**不算**。
# 此前 escalate 的闸门也被算进"已签"，另一侧一签就变成双岗齐备、案件可归档，
# "升级不放行"形同虚设（R10-B8）。
_SIGNED_CONCLUSIONS = (SIGNOFF_AGREE, "waived")

# 允许进入归档的案件状态（PRD 8.5）。
# 复议回环会产生三类后置状态：
#   · G1_SIGNED_OVERRIDE —— 撤销线索，重新签核生效 → 可归档；
#   · G2_UPHELD          —— 维持原结论，结论已定   → 可归档；
#   · RULE_FIX / G2_PENDING —— 还没结论（要修规则 / 升级人工）→ 不可归档。
# 此前只接受 G1_BOTH_SIGNED，申诉回环走到终点就是死路（R10-B7⑤）。
_ARCHIVE_ALLOWED_STATES = (
    CASE_G1_BOTH_SIGNED,
    CASE_G1_SIGNED_OVERRIDE,
    CASE_G2_UPHELD,
)

# 归档前必须齐备的证据四要素（FR-GATE-06 / HB-4）
_EVIDENCE_FIELDS = ("rule_id", "quote", "source_ref", "version_triple")

_SIGNED_EVENT = {
    SIGNOFF_AGREE: EVENT_HUMAN_SIGNED,
    SIGNOFF_REJECT: EVENT_HUMAN_REJECTED,
    SIGNOFF_ESCALATE: EVENT_HUMAN_ESCALATED,
}

NotificationSink = Callable[[dict[str, Any]], None]


@dataclass(frozen=True)
class Principal:
    """签核人身份上下文（权限模型接入后的注入形式，R7-Q3 ①）。"""

    actor: str
    roles: tuple[str, ...]
    source: str = "injected"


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


def actor_roles(session: Session, actor: str) -> list[str]:
    """对外：某账户在服务端资格表里登记的角色（接口层据此构造身份）。"""
    return _actor_roles(session, actor)


def _actor_roles(session: Session, actor: str) -> list[str]:
    """签核人在资格表里登记的角色。"""
    rows = session.scalars(
        select(SignerRegistry).where(SignerRegistry.actor == actor)
    ).all()
    return [row.role for row in rows]


def register_signer(
    session: Session,
    actor: str,
    role: str,
    *,
    source_ref: str | None = None,
) -> dict[str, Any]:
    """登记签核人资格（HB-9「含代签」落地的最小入口，R7-B4）。

    权限模型（PRD 8.8 / 9.8）接入前，资格来自这张登记表；接入后由调用方
    注入 `Principal`，本表可退役。
    """
    if not actor or not role:
        return {"ok": False, "reason": "签核人与角色都不得为空"}
    exists = session.scalars(
        select(SignerRegistry).where(
            SignerRegistry.actor == actor, SignerRegistry.role == role
        )
    ).first()
    if exists is not None:
        return {"ok": True, "created": False}
    session.add(SignerRegistry(actor=actor, role=role, source_ref=source_ref))
    session.flush()
    return {"ok": True, "created": True}


def import_signers(path, session: Session) -> Any:
    """从登记表批量导入签核人资格（试点/演示环境的初始化入口）。

    没有这一步，新部署的库里**一个资格都没有**，任何人都签不了核。
    返回与其它导入器一致的 `ImportReport`，便于统一统计与打印。
    生产应改由真实账户体系供给（PRD 9.8 权限模型）。
    """
    from ..catalog.importer import ImportReport, RowIssue, read_rows

    report = ImportReport(source=str(path))
    for idx, raw in read_rows(path):
        report.total_rows += 1
        row = {str(k).strip(): ("" if v is None else str(v).strip())
               for k, v in raw.items()}
        actor = row.get("签核人") or row.get("actor") or ""
        role = row.get("角色") or row.get("role") or ""
        source = row.get("来源") or row.get("source") or None
        if not actor or not role:
            report.invalid += 1
            report.issues.append(RowIssue(idx, "error", "签核人",
                                          "缺少签核人或角色，该行不入库", raw))
            continue
        result = register_signer(session, actor, role, source_ref=source)
        if result.get("created"):
            report.inserted += 1
        else:
            report.updated += 1
    session.flush()
    return report


def open_case(
    session: Session,
    case_result,
    raw_case: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """受理一个编排结果，建立案件记录与 handoff 快照。

    案件进入 **G1_PENDING**（等待双岗签核）。
    **已签核的案件不得直接重开**（R7-B3）：否则旧签核记录声称的"所依据线索快照"
    会与卷宗当前内容脱节。已签核的件要走 `reopen_case()` 开新一轮。
    """
    version = case_result.version_key or {}
    existing = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_result.case_id)
    ).first()
    if existing is not None:
        signed = session.scalars(
            select(SignoffRecord).where(
                SignoffRecord.case_id == case_result.case_id
            )
        ).all()
        if signed:
            return {
                "ok": False,
                "reason": "该案件已有签核记录，不得直接重开；请走 reopen_case() 开新一轮",
                "case_id": case_result.case_id,
                "round": existing.round,
            }
        record = existing
    else:
        record = CaseRecord(case_id=case_result.case_id, created_at=_now())
        session.add(record)

    record.region = version.get("region")
    service_date = version.get("service_date")
    if service_date:
        from datetime import date as _date
        try:
            record.service_date = _date.fromisoformat(str(service_date))
        except ValueError:
            record.service_date = None
    record.catalog_version = version.get("catalog_version")
    # 版本三元组直接取版本键的（本地拼装过 None 会与回放对不上，R7-S5）
    record.version_triple = version.get("version_triple") or (
        f"?~?@{version.get('catalog_version')}" if version.get("catalog_version") else None
    )
    record.handoff_json = _dump(case_result.handoff)
    if raw_case is not None:
        # 原始记录要固化：证据包第一层与案件回放都靠它（FR-GATE-04）
        record.raw_json = _dump(raw_case)
    record.coverage_json = _dump(case_result.coverage)
    record.version_key_json = _dump(case_result.version_key)
    record.audit_ref = case_result.audit_ref
    record.updated_at = _now()
    if getattr(case_result, "status", "") == STATUS_BLOCKED:
        # 硬阻断件也要**入卷留痕**（PRD 8.11 / R10-B13）：
        # 状态写 BLOCKED，不能写成 G1_PENDING —— 否则看起来像"在等签核"。
        record.status = CASE_BLOCKED
    elif not record.status or record.status == CASE_REVIEWING:
        record.status = CASE_G1_PENDING
    _sync_pending_actions(session, record)
    session.flush()
    _audit(session, record.case_id, "case.opened", {
        "status": record.status,
        "round": record.round,
        "audit_ref": record.audit_ref,
        "gate_requirements": list(case_result.gate_requirements),
        "conflict_count": len(case_result.conflicts),
    })
    session.flush()
    return {"ok": True, "case_id": record.case_id, "round": record.round,
            "status": record.status}


def reopen_case(
    session: Session,
    case_id: str,
    *,
    reason: str,
    actor: str | None = None,
) -> dict[str, Any]:
    """R7-B3：驳回 → 退回医师 → 改后重提。开**新一轮**，旧签核保留但不参与归档。"""
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在"}
    if not reason:
        return {"ok": False, "reason": "重提必须写明原因"}
    # 已归档是终态（PRD 8.5：唯一后继是 APPEALED）；已齐双岗的件应走归档而不是重开
    if record.status in (CASE_ARCHIVED, CASE_ARCHIVING):
        _audit(session, case_id, "case.reopen.denied", {
            "actor": actor, "status": record.status, "reason": reason,
            "hard_block": "STATE",
        })
        session.flush()
        return {"ok": False,
                "reason": f"案件状态 {record.status} 是终态，不得重开；"
                          "如需变更结论请走申诉回环（APPEALED）",
                "hard_block": "STATE"}
    if record.status == CASE_G1_BOTH_SIGNED:
        _audit(session, case_id, "case.reopen.denied", {
            "actor": actor, "status": record.status, "reason": reason,
            "hard_block": "STATE",
        })
        session.flush()
        return {"ok": False,
                "reason": "双岗已齐备，应走归档；确需作废请驳回后再重提",
                "hard_block": "STATE"}
    old_round = record.round
    record.round = old_round + 1
    record.status = CASE_G1_PENDING
    record.updated_at = _now()
    record.degradation_ack = None
    session.flush()
    _audit(session, case_id, "case.reopened", {
        "from_round": old_round, "to_round": record.round,
        "reason": reason, "actor": actor,
    })
    session.flush()
    return {"ok": True, "round": record.round, "status": record.status}


def _handoff_of(record: CaseRecord) -> dict[str, Any]:
    try:
        return json.loads(record.handoff_json or "{}")
    except json.JSONDecodeError:
        return {}


def _required_roles(record: CaseRecord) -> dict[str, str]:
    """需要哪几个闸门、各由谁签。

    **不按线索推导**（R7-B1）：两岗都必须签——"这一侧没线索"不等于
    "这一侧不用审"。跨闸门冲突存在时，还要两岗各签一次 cross 才算裁决。
    """
    required: dict[str, str] = {
        GATE_COST: GATE_ROLE[GATE_COST],
        GATE_DRUG: GATE_ROLE[GATE_DRUG],
    }
    handoff = _handoff_of(record)
    if handoff.get("cross_gate_flags"):
        required[CROSS_GATE] = " + ".join(CROSS_ROLES)
    return required


def _clue_snapshot(record: CaseRecord) -> dict[str, Any]:
    """所依据的线索集合版本快照（签核记录六要素之一）。"""
    handoff = _handoff_of(record)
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
    covers: list[str] | None = None,
    principal: Principal | None = None,
    notification_sink: NotificationSink | None = None,
) -> dict[str, Any]:
    """签核一个闸门。

    返回 {"ok": bool, "status": ..., "reason": ..., "hard_block": ...}。
    硬阻断：角色不符 / 含代签（HB-9）、六要素不齐（HB-11）、状态不允许签（R7-B2）。
    """
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "status": "", "reason": f"案件 {case_id} 不存在",
                "hard_block": None}

    # --- 状态守卫（R7-B2）---
    if record.status in _SIGN_FORBIDDEN_STATES:
        reason_text = _SIGN_FORBIDDEN_STATES[record.status]
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "actor": actor, "status": record.status,
            "reason": reason_text, "hard_block": "STATE",
        })
        session.flush()
        return {"ok": False, "status": record.status, "reason": reason_text,
                "hard_block": "STATE"}

    # --- 签核结论值域（R11-Z-6）---
    # 此前 if/elif 精确匹配 reject / escalate，**其余任意字符串走 else 计为已签** ——
    # HTTP 传 "ESCALATE"（大写）也能被算成认可。接口层与库层必须是同一条规则。
    if conclusion not in SIGNOFF_CONCLUSIONS:
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "actor": actor, "conclusion": conclusion,
            "reason": "签核结论取值非法", "hard_block": HB_SIGNOFF_FIELDS,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": (f"签核结论只能是 {'/'.join(SIGNOFF_CONCLUSIONS)}，"
                           f"收到 {conclusion!r}"),
                "hard_block": HB_SIGNOFF_FIELDS}

    # --- 闸门与角色（HB-9）---
    if gate in GATE_ROLE:
        expected_role = GATE_ROLE[gate]
        if role != expected_role:
            _audit(session, case_id, "human.gate.denied", {
                "gate": gate, "role": role, "expected_role": expected_role,
                "actor": actor, "hard_block": HB_SIGNOFF_ROLE,
            })
            session.flush()
            return {"ok": False, "status": record.status,
                    "reason": f"该闸门须由「{expected_role}」签核，本次签核角色为「{role}」",
                    "hard_block": HB_SIGNOFF_ROLE}
    elif gate == CROSS_GATE:
        if role not in CROSS_ROLES:
            _audit(session, case_id, "human.gate.denied", {
                "gate": gate, "role": role, "actor": actor,
                "hard_block": HB_SIGNOFF_ROLE,
            })
            session.flush()
            return {"ok": False, "status": record.status,
                    "reason": f"跨闸门裁决须由「{' / '.join(CROSS_ROLES)}」签核",
                    "hard_block": HB_SIGNOFF_ROLE}
    else:
        return {"ok": False, "status": record.status,
                "reason": f"未知闸门 {gate}", "hard_block": HB_SIGNOFF_ROLE}

    # --- 签核人资格与代签（R7-B4）---
    if principal is not None:
        actor_roles = list(principal.roles)
        if principal.actor != actor:
            return {"ok": False, "status": record.status,
                    "reason": "签核人与注入的 Principal 不一致", "hard_block": HB_SIGNOFF_ROLE}
    else:
        actor_roles = _actor_roles(session, actor)
    if role not in actor_roles:
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "actor": actor, "role": role,
            "actor_roles": actor_roles, "hard_block": HB_SIGNOFF_ROLE,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": f"签核人「{actor}」未登记「{role}」资格（不得代签）",
                "hard_block": HB_SIGNOFF_ROLE}

    round_no = record.round or 1
    current = session.scalars(
        select(SignoffRecord).where(
            SignoffRecord.case_id == case_id,
            SignoffRecord.round == round_no,
        )
    ).all()
    # 同一自然人不得签两岗（FR-GATE-01）
    # cross 是"双岗共同裁决"，由同一批人签，不受两岗互斥约束
    other_gates = sorted({
        row.gate for row in current
        if row.actor == actor and row.gate != gate
        and row.gate in (GATE_COST, GATE_DRUG) and gate in (GATE_COST, GATE_DRUG)
        and row.conclusion != "waived"     # 免除声明不是"签了另一岗"
    })
    if other_gates:
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "actor": actor, "other_gates": other_gates,
            "hard_block": HB_SIGNOFF_ROLE,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": f"签核人「{actor}」本轮已签 {'/'.join(other_gates)}，"
                          "同一自然人不得签两岗（FR-GATE-01）",
                "hard_block": HB_SIGNOFF_ROLE}

    # --- 六要素（HB-11）---
    snapshot = clue_snapshot or _clue_snapshot(record)
    missing = [f for f, v in (("签核人", actor), ("角色", role), ("结论", conclusion),
                              ("理由", reason)) if not v]
    if not snapshot:
        missing.append("所依据的线索集合版本快照")
    if missing:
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
            SignoffRecord.round == round_no,
            SignoffRecord.gate == gate,
            SignoffRecord.role == role,
        )
    ).first()
    if existing is not None:
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "role": role, "actor": actor, "round": round_no,
            "reason": "该闸门本轮已签核，签核记录不可修改（追加写）",
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": "该闸门本轮已签核，签核记录只追加不可改", "hard_block": None}

    session.add(SignoffRecord(
        case_id=case_id, round=round_no, gate=gate, role=role, actor=actor,
        conclusion=conclusion, reason=reason,
        clue_snapshot=_dump(snapshot),
        covers_json=_dump(list(covers)) if covers else None,
        version_triple=record.version_triple,
        created_at=_now(),
    ))
    record.updated_at = _now()

    if conclusion == SIGNOFF_REJECT:
        record.status = CASE_G1_REJECTED           # 整件挂起（PRD 8.5）
        # 双向提醒（FR-GATE-02）：另一方要知道自己被挂起了
        other = ROLE_CLINICAL_PHARMACIST if role == ROLE_COST_REVIEWER else ROLE_COST_REVIEWER
        _notify_rows(session, case_id, "rejected", other, {
            "gate": gate, "actor": actor, "reason": reason,
            "note": "一方驳回即整件挂起，另一方待办失效",
        })
        _notify(notification_sink, {
            "type": "signoff.rejected", "case_id": case_id, "gate": gate,
            "role": role, "actor": actor, "reason": reason,
            "note": "一方驳回即整件挂起，另一方待办失效（FR-GATE-02）",
        })
    elif conclusion == SIGNOFF_ESCALATE:
        record.status = CASE_G1_PENDING             # 升级但**不放行**（DG-9）
        record.escalated_at = _now()
        _notify(notification_sink, {
            "type": "signoff.escalated", "case_id": case_id, "gate": gate,
            "role": role, "actor": actor, "reason": reason,
        })
    else:
        # **只认"认可"**：升级（escalate）是"升级但不放行"（DG-9），
        # 此前把 escalate 的闸门也算进已签集合 → 另一侧一签就变成
        # G1_BOTH_SIGNED，案件可归档，"升级不放行"形同虚设（R10-B8）。
        signed_gates = {
            row.gate for row in current if row.conclusion in _SIGNED_CONCLUSIONS
        } | {gate}
        if GATE_COST in signed_gates and GATE_DRUG in signed_gates:
            record.status = CASE_G1_BOTH_SIGNED
        elif gate == GATE_COST:
            record.status = CASE_G1_COST_SIGNED
        elif gate == GATE_DRUG:
            record.status = CASE_G1_DRUG_SIGNED
        else:
            record.status = CASE_G1_PENDING
        pending = _pending_gates(session, record)
        if pending:
            for item in pending:
                _notify_rows(session, case_id, "pending", item["role"], {
                    "gate": item["gate"], "actor": actor,
                    "note": "该闸门待你签核",
                })
        _notify(notification_sink, {
            "type": "signoff.signed", "case_id": case_id, "gate": gate,
            "role": role, "actor": actor, "pending": pending,
        })

    _sync_pending_actions(session, record)
    _audit(session, case_id, _SIGNED_EVENT.get(conclusion, EVENT_HUMAN_SIGNED), {
        "gate": gate, "role": role, "actor": actor, "result": conclusion,
        "status": record.status, "reason": reason, "round": round_no,
        "covers": list(covers) if covers else None,
    })
    session.flush()
    return {"ok": True, "status": record.status, "reason": "", "hard_block": None,
            "round": round_no}


def _notify(sink: NotificationSink | None, payload: dict[str, Any]) -> None:
    """通知出口（FR-GATE-02 双向提醒 / DG-9 超时升级的挂载点）。

    没挂 sink 时只写审计事件——但**入口存在**：接上通知系统即可生效。
    """
    if sink is not None:
        sink(payload)


def _sync_pending_actions(session: Session, record: CaseRecord) -> None:
    """把"谁还要签、到期时间"落到案件记录（FR-GATE-02 双向提醒 / DG-9 超时升级的载体）。"""
    due_days = 1
    actions = [
        {"gate": item["gate"], "role": item["role"],
         "due_at": (_now() + timedelta(days=due_days)).isoformat(),
         "action": "签核"}
        for item in _pending_gates(session, record)
    ]
    record.pending_actions_json = _dump(actions)
    session.flush()


def _pending_gates(session: Session, record: CaseRecord) -> list[dict[str, Any]]:
    required = _required_roles(record)
    signed = {
        (row.gate, row.role) for row in session.scalars(
            select(SignoffRecord).where(
                SignoffRecord.case_id == record.case_id,
                SignoffRecord.round == (record.round or 1),
            )
        ).all() if row.conclusion in _SIGNED_CONCLUSIONS
    }
    pending: list[dict[str, Any]] = []
    for gate, role in required.items():
        if gate == CROSS_GATE:
            for one in CROSS_ROLES:
                if (gate, one) not in signed:
                    pending.append({"gate": gate, "role": one})
        elif (gate, role) not in signed:
            pending.append({"gate": gate, "role": role})
    return pending


def list_cases(
    session: Session,
    *,
    status: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """案件列表（演示工作台用；只读，不改任何状态）。

    列表项刻意带**线索分布**（违规 / 提示 / 候选）与未判定条数：
    审核员扫一眼就知道这是一件"要处理"还是"只是提示"的件。
    """
    stmt = select(CaseRecord).order_by(CaseRecord.created_at.desc())
    if status:
        stmt = stmt.where(CaseRecord.status == status)
    rows = session.scalars(stmt.limit(max(1, min(limit, 500)))).all()
    out: list[dict[str, Any]] = []
    for record in rows:
        handoff = _handoff_of(record)
        refs = handoff.get("evidence_refs") or []
        groups = [str(ref.get("group") or "") for ref in refs]
        coverage = handoff.get("coverage_report") or {}
        out.append({
            "case_id": record.case_id,
            "status": record.status,
            "round": record.round,
            "region": record.region,
            "service_date": (record.service_date.isoformat()
                             if record.service_date else None),
            "catalog_version": record.catalog_version,
            "version_triple": record.version_triple,
            "audit_ref": record.audit_ref,
            "created_at": (record.created_at.isoformat()
                           if record.created_at else None),
            "clue_count": len(refs),
            "violation_count": groups.count("violation"),
            "advisory_count": groups.count("advisory"),
            "candidate_count": groups.count("candidate"),
            "conflict_count": len(handoff.get("cross_gate_flags") or []),
            "undetermined_lines": coverage.get("undetermined_lines"),
            "undetermined_prescriptions": coverage.get("undetermined_prescriptions"),
            "degradation_count": len(handoff.get("degradation_flags") or []),
        })
    return out


def case_detail(session: Session, case_id: str) -> dict[str, Any]:
    """案件完整详情（演示工作台用；只读）。

    线索来自**受理时固化的 handoff 快照**（`evidence_refs`），
    **不重算** —— 与 FR-APPEAL-02「申诉复核以快照为准」同源（HB-10）。
    """
    from ..models import AppealRecord
    from .appeal import SUBJECT_ROLE, eligible_reviewers

    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"found": False}
    handoff = _handoff_of(record)
    appeals = session.scalars(
        select(AppealRecord).where(AppealRecord.case_id == case_id)
        .order_by(AppealRecord.id)
    ).all()
    # 证据包是否已就绪：复议的前置是六层齐备（HB-7），前端据此决定
    # 「裁定」是直接提交还是先组装证据包。
    pack_ready = {
        row.appeal_id: bool(row.complete)
        for row in session.scalars(
            select(EvidencePack).where(
                EvidencePack.appeal_id.in_([row.id for row in appeals])
            )
        ).all()
    } if appeals else {}
    return {
        "found": True,
        "case": {
            "case_id": record.case_id,
            "status": record.status,
            "round": record.round,
            "region": record.region,
            "service_date": (record.service_date.isoformat()
                             if record.service_date else None),
            "catalog_version": record.catalog_version,
            "version_triple": record.version_triple,
            "audit_ref": record.audit_ref,
            "created_at": (record.created_at.isoformat()
                           if record.created_at else None),
            "updated_at": (record.updated_at.isoformat()
                           if record.updated_at else None),
            "escalated_at": (record.escalated_at.isoformat()
                             if record.escalated_at else None),
        },
        "handoff": handoff,
        "status": case_status(session, case_id),
        "appeals": [
            {
                "id": row.id,
                "clue_id": row.clue_id,
                "appellant_role": row.appellant_role,
                "reason": row.reason,
                "expected_action": row.expected_action,
                "status": row.status,
                "decision": row.decision,
                "decision_reason": row.decision_reason,
                "decided_by": row.decided_by,
                "decided_role": row.decided_role,
                # 可裁决人（含回避原签核人）：前端据此把「裁定」按钮
                # 置灰或放行。此前前端拿不到这份名单，只能靠"当前角色
                # 是不是对的岗位"猜，猜错就变成静默的不可裁决。
                "eligible_reviewers": eligible_reviewers(session, row),
                "required_role": SUBJECT_ROLE.get(
                    str(row.clue_id or "").partition(":")[0], ""),
                "pack_ready": bool(pack_ready.get(row.id)),
            }
            for row in appeals
        ],
    }


def case_status(session: Session, case_id: str) -> dict[str, Any]:
    """案件当前状态、双岗签核情况与待办。"""
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"found": False, "status": "", "signed": {}, "pending": [], "archivable": False}
    round_no = record.round or 1
    signoffs = session.scalars(
        select(SignoffRecord).where(
            SignoffRecord.case_id == case_id,
            SignoffRecord.round == round_no,
        ).order_by(SignoffRecord.id)
    ).all()
    # `signed` 回答"哪一岗签了"，简化确认（gate=confirm）不是闸门签核，不进这张表
    signed = {row.gate: row.role for row in signoffs if row.gate != CONFIRM_GATE}
    archive = can_archive(session, case_id)
    clean_confirm_needed = bool(
        archive["hard_block"] == "HB-6"
        and "简化确认" in (archive["reason"] or "")
    )
    return {
        "found": True,
        "status": record.status,
        "round": round_no,
        "version_triple": record.version_triple,
        "audit_ref": record.audit_ref,
        "signed": signed,
        "required": _required_roles(record),
        "pending": _pending_gates(session, record),
        "signoffs": [
            {
                "gate": row.gate, "role": row.role, "actor": row.actor,
                "conclusion": row.conclusion, "reason": row.reason,
                "clue_snapshot": row.clue_snapshot,
                "covers": row.covers_json,
                "version_triple": row.version_triple,
                "created_at": row.created_at.isoformat(),
            }
            for row in signoffs
        ],
        "archivable": archive["allowed"],
        "archive_block_reason": archive["reason"],
        # 前端据此决定要不要显示「简化确认」按钮（双免除件归档前的唯一出口）
        "clean_confirm_needed": clean_confirm_needed,
        "clean_confirmed": any(
            row.gate == CONFIRM_GATE and row.conclusion == CONFIRM_CONCLUSION
            for row in signoffs
        ),
    }


def waive_gate(
    session: Session,
    case_id: str,
    *,
    gate: str,
    actor: str,
    role: str,
    reason: str,
) -> dict[str, Any]:
    """显式声明"该侧本轮没有可判定内容"，从而免除该岗签核（R8-Q1 决策）。

    归档默认要求两岗都签（这是对第 7 轮 R7-B1 的正确修复），
    但**纯费用件**确实没有任何用药判定内容，让药师陪签一张空单没有业务含义。
    因此给一个**显式、留痕、有人负责**的出口，而不是把归档门重新放宽：

      · 只能由**被免除那一岗之外的另一方**或规则维护岗声明；
      · 必须写理由；
      · 声明写进签核流（`gate=<该侧>, conclusion=waived`），回放时看得见；
      · 带降级标记（该侧闸门执行失败）**不允许**用本函数免除——
        "没跑成"不等于"没内容"，那种情形必须走降级确认。
    """
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在"}
    if gate not in (GATE_COST, GATE_DRUG):
        return {"ok": False, "reason": "只能免除 cost / drug 两岗之一"}
    if not reason or not actor or not role:
        return {"ok": False, "reason": "声明免除必须写明声明人、角色与理由"}

    handoff = _handoff_of(record)
    degraded_scopes = {
        f.get("scope") for f in (handoff.get("degradation_flags") or [])
    }
    if (gate == GATE_COST and "cost_gate" in degraded_scopes) or (
        gate == GATE_DRUG and "drug_gate" in degraded_scopes
    ):
        return {"ok": False,
                "reason": "该侧闸门执行失败属于降级，不是"
                          "没有判定内容；请用 acknowledge_degradation() 确认降级",
                "hard_block": "DG"}
    if record.status in _SIGN_FORBIDDEN_STATES:
        return {"ok": False, "reason": _SIGN_FORBIDDEN_STATES[record.status],
                "hard_block": "STATE"}

    # 声明人资格（R10-B7④）：文档写明"只能由被免除那一岗之外的另一方
    # 或规则维护岗声明"，此前只把 actor/role **记下来**、不核验 ——
    # 任何在册账户都能替对方声明"这一侧没有判定内容"。
    actor_roles = _actor_roles(session, actor)
    other_role = GATE_ROLE[GATE_DRUG if gate == GATE_COST else GATE_COST]
    if role not in actor_roles:
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "actor": actor, "role": role,
            "actor_roles": actor_roles, "reason": "声明人未登记该角色资格",
            "hard_block": HB_SIGNOFF_ROLE,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": f"声明人「{actor}」未登记「{role}」资格",
                "hard_block": HB_SIGNOFF_ROLE}
    if role not in (other_role, ROLE_RULE_MAINTAINER):
        _audit(session, case_id, "human.gate.denied", {
            "gate": gate, "actor": actor, "role": role,
            "reason": "免除声明只能由对侧岗位或规则维护岗作出",
            "hard_block": HB_SIGNOFF_ROLE,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": (f"「{gate}」侧的免除声明只能由对侧岗位「{other_role}」"
                           f"或规则维护岗作出，当前声明角色为「{role}」"),
                "hard_block": HB_SIGNOFF_ROLE}

    snapshot = _clue_snapshot(record)
    # 只有"该侧确实一条线索都没有"才允许免除
    side_types = {"cost": ("fee_line",), "drug": ("prescription", "drug_pair")}[gate]
    side_clues = [
        ref for ref in (snapshot.get("evidence_refs") or [])
        if ref.get("subject_type") in side_types
    ]
    if side_clues:
        return {"ok": False,
                "reason": f"该侧存在 {len(side_clues)} 条线索，不是无判定项，不得免除签核",
                "hard_block": "HB-6"}

    session.add(SignoffRecord(
        case_id=case_id, round=record.round or 1, gate=gate, role=role, actor=actor,
        conclusion="waived", reason=reason,
        clue_snapshot=_dump(snapshot), version_triple=record.version_triple,
        created_at=_now(),
    ))
    record.updated_at = _now()
    _audit(session, case_id, "human.gate.waived", {
        "gate": gate, "role": role, "actor": actor, "reason": reason,
        "round": record.round,
    })
    signed_gates = {
        row.gate for row in session.scalars(
            select(SignoffRecord).where(
                SignoffRecord.case_id == case_id,
                SignoffRecord.round == (record.round or 1),
            )
        ).all() if row.conclusion in _SIGNED_CONCLUSIONS
    } | {gate}
    if GATE_COST in signed_gates and GATE_DRUG in signed_gates:
        record.status = CASE_G1_BOTH_SIGNED
    session.flush()
    _sync_pending_actions(session, record)
    session.flush()
    return {"ok": True, "status": record.status, "gate": gate}


def confirm_no_findings(
    session: Session,
    case_id: str,
    *,
    actor: str,
    role: str,
    reason: str,
    principal: Principal | None = None,
) -> dict[str, Any]:
    """简化确认：两侧都无判定项（双免除）的案件，归档前的人工出口（R14-B1）。

    为什么需要它：`can_archive` 要求本轮至少一条人工「认可」，否则两条
    免除声明就能把一件**零人工结论**的案件送进归档终态。但纯干净件两侧
    确实都没有可判定内容，让两岗各签一张"认可线索"的空单没有业务含义 ——
    因此给一个**显式、留痕、有人负责**的出口：

      · 只能由**签核岗**（医保办 / 临床药师）作出，规则维护岗不审案件；
      · 两侧本轮**必须都真的没有本侧线索**（有线索就不是"无判定项"）；
      · 两侧本轮**必须都已签完**（免除或认可），确认是最后一步；
      · 写进签核流（`gate=confirm` / `conclusion=confirmed`），回放看得见。
    """
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在", "hard_block": None}
    if not (actor and role and reason):
        return {"ok": False, "status": record.status,
                "reason": "简化确认必须写明确认人、角色与理由",
                "hard_block": HB_SIGNOFF_FIELDS}
    if record.status in _SIGN_FORBIDDEN_STATES:
        reason_text = _SIGN_FORBIDDEN_STATES[record.status]
        _audit(session, case_id, "human.case.denied", {
            "actor": actor, "role": role, "status": record.status,
            "reason": reason_text, "hard_block": "STATE",
        })
        session.flush()
        return {"ok": False, "status": record.status, "reason": reason_text,
                "hard_block": "STATE"}
    if role not in CROSS_ROLES:
        _audit(session, case_id, "human.case.denied", {
            "actor": actor, "role": role, "reason": "简化确认只能由签核岗作出",
            "hard_block": HB_SIGNOFF_ROLE,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": (f"简化确认只能由医保办或临床药师作出，"
                           f"当前角色为「{role}」"),
                "hard_block": HB_SIGNOFF_ROLE}

    # 资格与代签（HB-9）：与 sign() 同一条规则
    if principal is not None:
        if principal.actor != actor:
            return {"ok": False, "status": record.status,
                    "reason": "确认人与注入的 Principal 不一致",
                    "hard_block": HB_SIGNOFF_ROLE}
        actor_roles = list(principal.roles)
    else:
        actor_roles = _actor_roles(session, actor)
    if role not in actor_roles:
        _audit(session, case_id, "human.case.denied", {
            "actor": actor, "role": role, "actor_roles": actor_roles,
            "reason": "确认人未登记该角色资格", "hard_block": HB_SIGNOFF_ROLE,
        })
        session.flush()
        return {"ok": False, "status": record.status,
                "reason": f"确认人「{actor}」未登记「{role}」资格（不得代签）",
                "hard_block": HB_SIGNOFF_ROLE}

    snapshot = _clue_snapshot(record)
    side_types = {"cost": ("fee_line",), "drug": ("prescription", "drug_pair")}
    for gate, types in side_types.items():
        count = len([ref for ref in (snapshot.get("evidence_refs") or [])
                     if ref.get("subject_type") in types])
        if count:
            _audit(session, case_id, "human.case.denied", {
                "actor": actor, "role": role, "gate": gate, "clues": count,
                "reason": "该侧有线索，不得用简化确认代替签核",
                "hard_block": "HB-6",
            })
            session.flush()
            return {"ok": False, "status": record.status,
                    "reason": (f"「{gate}」侧有 {count} 条线索，不是无判定项；"
                               "请按正常签核流程处置，不得用简化确认代替"),
                    "hard_block": "HB-6"}

    round_no = record.round or 1
    current = session.scalars(
        select(SignoffRecord).where(
            SignoffRecord.case_id == case_id,
            SignoffRecord.round == round_no,
        )
    ).all()
    signed_gates = {row.gate for row in current
                    if row.conclusion in _SIGNED_CONCLUSIONS}
    missing = [g for g in (GATE_COST, GATE_DRUG) if g not in signed_gates]
    if missing:
        return {"ok": False, "status": record.status,
                "reason": ("双岗签核未齐备：" + "、".join(missing)
                           + "，简化确认只能在两侧都签完之后作出"),
                "hard_block": "HB-6"}
    if any(row.gate == CONFIRM_GATE and row.role == role for row in current):
        return {"ok": False, "status": record.status,
                "reason": "本轮该岗位已做过简化确认，记录只追加不可改",
                "hard_block": None}

    session.add(SignoffRecord(
        case_id=case_id, round=round_no, gate=CONFIRM_GATE, role=role,
        actor=actor, conclusion=CONFIRM_CONCLUSION, reason=reason,
        clue_snapshot=_dump(snapshot), version_triple=record.version_triple,
        created_at=_now(),
    ))
    record.updated_at = _now()
    _audit(session, case_id, "human.case.confirmed_clean", {
        "actor": actor, "role": role, "reason": reason, "round": round_no,
    })
    _sync_pending_actions(session, record)
    session.flush()
    return {"ok": True, "status": record.status, "gate": CONFIRM_GATE}


def can_archive(session: Session, case_id: str) -> dict[str, Any]:
    """归档前校验（HB-6 + HB-11 + FR-GATE-06）。

    五道闸门，缺一不可：
      ① cost + drug **两岗都有签核记录**（不按线索推导，R7-B1）；
      ①' 本轮**至少有一条人工「认可」**结论 —— 两侧都是免除声明时，
         须有任一签核岗做过一次**简化确认**（R14-B1 / Q-1'' 裁决）；
      ② 存在跨闸门冲突时，两岗各签一次 cross，冲突才算裁决；
      ③ 带降级标记（degradation_flags / GATE_ERROR）的案件须人工确认过降级；
      ④ handoff 的证据引用四要素齐备（FR-GATE-06）。

    闸①' 的来历：1.25 的裁决写的是"双免除件必须走一次简化确认才可归档"，
    但当时**代码零改动** —— 两条豁免声明就能把一件零人工结论的案件送进
    归档终态（第 14 轮 R14-B1 实测）。这次把它真正接上。
    """
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"allowed": False, "reason": f"案件 {case_id} 不存在", "hard_block": None}
    round_no = record.round or 1
    signoffs = session.scalars(
        select(SignoffRecord).where(
            SignoffRecord.case_id == case_id,
            SignoffRecord.round == round_no,
        )
    ).all()
    # 闸①只认**认可 / 免除**的签核（R11-Z-5）：
    # escalate（升级但不放行，DG-9）此前也被算进"已签"，
    # 于是"用药侧升级 → 申诉维持 → G2_UPHELD → 归档"这条路径能让
    # 用药侧从未认可的案件归档。
    signed_gates = {row.gate for row in signoffs
                    if row.conclusion in _SIGNED_CONCLUSIONS}
    signed_cross = {row.role for row in signoffs if row.gate == CROSS_GATE}

    missing_gates = [g for g in (GATE_COST, GATE_DRUG) if g not in signed_gates]
    if missing_gates:
        return {
            "allowed": False,
            "reason": "双岗签核未齐备：" + "、".join(missing_gates) + "（HB-6）",
            "hard_block": "HB-6",
        }

    # 闸①'（R14-B1）：本轮必须至少有一条**人工「认可」**。
    # 只认 cost / drug / cross 三个闸门的 agree —— 简化确认（gate=confirm）
    # 单独算，不冒充"认可"。
    agrees = [
        row for row in signoffs
        if row.conclusion == SIGNOFF_AGREE
        and row.gate in (GATE_COST, GATE_DRUG, CROSS_GATE)
    ]
    if not agrees:
        confirms = [
            row for row in signoffs
            if row.gate == CONFIRM_GATE and row.conclusion == CONFIRM_CONCLUSION
        ]
        if not confirms:
            return {
                "allowed": False,
                "reason": ("本轮没有任何人工「认可」结论：两侧均为免除声明，"
                           "须由任一签核岗做一次简化确认（确认两侧确无可判定内容）"
                           "后方可归档（HB-6）"),
                "hard_block": "HB-6",
            }

    handoff = _handoff_of(record)
    conflicts = handoff.get("cross_gate_flags") or []
    if conflicts and not set(CROSS_ROLES) <= signed_cross:
        return {
            "allowed": False,
            "reason": f"跨闸门冲突 {len(conflicts)} 处未裁决，两岗须各签一次 cross（HB-6）",
            "hard_block": "HB-6",
        }

    degradation = handoff.get("degradation_flags") or []
    if degradation and not record.degradation_ack:
        return {
            "allowed": False,
            "reason": "案件带降级标记，须人工确认降级后方可归档（DG-1/DG-2）",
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

    bad_refs = [
        ref for ref in (handoff.get("evidence_refs") or [])
        if any(not (ref.get(field) or "").strip() for field in _EVIDENCE_FIELDS)
    ]
    if bad_refs:
        return {
            "allowed": False,
            "reason": f"证据包不完整：{len(bad_refs)} 条线索缺出处/版本（FR-GATE-06 / HB-4）",
            "hard_block": "HB-4",
        }
    return {"allowed": True, "reason": "", "hard_block": None}


def acknowledge_degradation(
    session: Session, case_id: str, *, actor: str, reason: str
) -> dict[str, Any]:
    """人工确认降级（带降级标记的案件归档前的必经一步，R7-B1③）。"""
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在"}
    if not actor or not reason:
        return {"ok": False, "reason": "确认降级必须记录确认人与理由"}
    record.degradation_ack = _dump({"actor": actor, "reason": reason,
                                    "at": _now().isoformat()})
    record.updated_at = _now()
    session.flush()
    _audit(session, case_id, "case.degradation_acknowledged", {
        "actor": actor, "reason": reason,
    })
    session.flush()
    return {"ok": True}


def archive_case(
    session: Session,
    case_id: str,
    *,
    actor: str,
    evidence_pack_ready: bool = True,
    reason: str | None = None,
) -> dict[str, Any]:
    """归档（PRD 8.5：`ARCHIVING` 的唯一合法前驱是 `G1_BOTH_SIGNED`）。

    此前 `ARCHIVING` / `ARCHIVED` 两个状态**没有任何写入路径**，
    归档动作只存在于"能不能归档"的判定里（第 8 轮 R8-B8 的根因之一）。
    """
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在"}
    if record.status not in _ARCHIVE_ALLOWED_STATES:
        _audit(session, case_id, "case.archive.denied", {
            "actor": actor, "status": record.status, "hard_block": "HB-6",
        })
        session.flush()
        return {"ok": False,
                "reason": f"当前状态 {record.status}，双岗未齐不得进入归档（HB-6）",
                "hard_block": "HB-6"}
    record.status = CASE_ARCHIVING
    record.updated_at = _now()
    gate = can_archive(session, case_id)
    if not gate["allowed"]:
        # G3 校验失败 → 退回 REVIEWING，不带着缺项归档（PRD 8.5 禁止迁移 4）
        record.status = CASE_G1_PENDING
        session.flush()
        _audit(session, case_id, "case.archive.denied", {
            "actor": actor, "reason": gate["reason"], "hard_block": gate["hard_block"],
            "back_to": record.status,
        })
        session.flush()
        return {"ok": False, "reason": gate["reason"], "hard_block": gate["hard_block"]}
    if not evidence_pack_ready:
        record.status = CASE_G1_PENDING
        session.flush()
        _audit(session, case_id, "case.archive.denied", {
            "actor": actor, "reason": "证据包不齐", "hard_block": "HB-7",
        })
        session.flush()
        return {"ok": False, "reason": "证据包不齐，退回补全（HB-7）",
                "hard_block": "HB-7"}
    record.status = CASE_ARCHIVED
    record.updated_at = _now()
    session.flush()
    _audit(session, case_id, "case.archived", {
        "actor": actor, "audit_ref": record.audit_ref,
        "version_triple": record.version_triple, "round": record.round,
        "reason": reason or "",
    })
    session.flush()
    return {"ok": True, "status": record.status}


def escalate(
    session: Session,
    case_id: str,
    *,
    actor: str,
    role: str,
    reason: str,
    notification_sink: NotificationSink | None = None,
) -> dict[str, Any]:
    """签核超时 / 无资格时的升级（FR-GATE-05 / DG-9）：升级但**不放行**。"""
    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"ok": False, "reason": f"案件 {case_id} 不存在"}
    record.updated_at = _now()
    record.escalated_at = _now()
    session.flush()
    _audit(session, case_id, EVENT_HUMAN_ESCALATED, {
        "actor": actor, "role": role, "reason": reason, "status": record.status,
        "note": "升级不放行（DG-9）",
    })
    session.flush()
    _notify(notification_sink, {
        "type": "signoff.escalated", "case_id": case_id, "role": role,
        "actor": actor, "reason": reason,
    })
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

# ---------------------------------------------------------------- 通知（FR-GATE-02）

def _notify_rows(
    session: Session,
    case_id: str,
    kind: str,
    recipient_role: str | None,
    payload: dict[str, Any],
    channel: str = "inbox",
) -> list[Notification]:
    """写通知投递记录（可投递、可已读），并落审计事件。"""
    row = Notification(
        case_id=case_id, kind=kind, recipient_role=recipient_role,
        channel=channel, payload_json=_dump(payload), created_at=_now(),
    )
    session.add(row)
    session.flush()
    _audit(session, case_id, "notification.created", {
        "kind": kind, "recipient_role": recipient_role, **payload,
    })
    return [row]


def dispatch_notifications(
    session: Session,
    sink: NotificationSink | None = None,
) -> dict[str, Any]:
    """把未投递的通知交给通知通道（FR-GATE-02 双向提醒）。

    没有挂 sink 时**不算投递成功**——只记在库里等人看，
    与"已提醒"不是一回事。
    """
    rows = session.scalars(
        select(Notification).where(Notification.delivered_at.is_(None))
        .order_by(Notification.id)
    ).all()
    delivered = 0
    for row in rows:
        payload = {
            "case_id": row.case_id, "kind": row.kind,
            "recipient_role": row.recipient_role, "channel": row.channel,
        }
        if sink is not None:
            sink(payload)
            row.delivered_at = _now()
            delivered += 1
    session.flush()
    return {"pending": len(rows), "delivered": delivered,
            "note": "未挂通知通道时只入库不投递" if sink is None else ""}


def notifications_for(session: Session, case_id: str) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(Notification).where(Notification.case_id == case_id)
        .order_by(Notification.id)
    ).all()
    return [
        {"id": r.id, "kind": r.kind, "recipient_role": r.recipient_role,
         "channel": r.channel, "created_at": r.created_at.isoformat(),
         "delivered_at": r.delivered_at.isoformat() if r.delivered_at else None,
         "read_at": r.read_at.isoformat() if r.read_at else None}
        for r in rows
    ]


# ---------------------------------------------------------------- 超时升级（DG-9 / FR-GATE-05）

def scan_overdue_signoffs(
    session: Session,
    *,
    now: datetime | None = None,
    grace_hours: int = 24,
) -> dict[str, Any]:
    """扫描超时未签的案件并升级（DG-9 / FR-GATE-05）。

    **升级但不放行**：状态保持待处理，只是升级给上级并通知。
    """
    now = now or _now()
    deadline = now - timedelta(hours=grace_hours)
    overdue: list[dict[str, Any]] = []
    for case in session.scalars(select(CaseRecord).order_by(CaseRecord.id)).all():
        if case.status not in (CASE_G1_PENDING, CASE_G1_COST_SIGNED, CASE_G1_DRUG_SIGNED):
            continue
        pending = _pending_gates(session, case)
        if not pending:
            continue
        actions = json.loads(case.pending_actions_json or "[]")
        stale = [a for a in actions
                 if a.get("due_at") and a["due_at"] < deadline.isoformat()]
        if not stale:
            continue
        overdue.append({
            "case_id": case.case_id, "status": case.status,
            "pending": pending, "overdue_actions": stale,
        })
        if case.escalated_at is None:
            case.escalated_at = now
            _audit(session, case.case_id, "human.gate.escalated", {
                "reason": f"签核超时超过 {grace_hours} 小时（DG-9）",
                "pending": pending, "note": "升级但不放行",
            })
            _notify_rows(session, case.case_id, "overdue", "上级",
                         {"pending": pending, "grace_hours": grace_hours})
    session.flush()
    return {"overdue_count": len(overdue), "overdue": overdue,
            "note": "升级不放行（DG-9）"}


# ---------------------------------------------------------------- 案件回放（FR-GATE-04）

def replay_case(
    session: Session,
    case_id: str,
    *,
    at: datetime | None = None,
) -> dict[str, Any]:
    """按任意时点重建当时的规则版本、目录版本与签核轨迹（FR-GATE-04）。

    依据以快照固化，**不在回放时用最新版重算**（HB-10）。
    """
    from ..models import SignoffRecord as _Signoff
    from ..rules import production_rules

    record = session.scalars(
        select(CaseRecord).where(CaseRecord.case_id == case_id)
    ).first()
    if record is None:
        return {"found": False, "reason": f"案件 {case_id} 不存在"}
    version_key = _load_json(record.version_key_json) or {}
    signoffs = session.scalars(
        select(_Signoff).where(_Signoff.case_id == case_id)
        .order_by(_Signoff.id)
    ).all()
    if at is not None:
        signoffs = [s for s in signoffs if s.created_at <= at]
    trail = audit_trail(session, case_id)
    if at is not None:
        trail = [e for e in trail if e["at"] <= at.isoformat()]
    day = version_key.get("service_date")
    rules = production_rules(session, date.fromisoformat(day)) if day else {}
    return {
        "found": True,
        "case_id": case_id,
        "at": at.isoformat() if at else None,
        "version_key": version_key,
        "version_triple": record.version_triple,
        "round": record.round,
        "status": record.status,
        "rule_releases": sorted(rules),
        "signoffs": [
            {"gate": s.gate, "role": s.role, "actor": s.actor,
             "conclusion": s.conclusion, "at": s.created_at.isoformat()}
            for s in signoffs
        ],
        "audit_trail": trail,
        "note": "依据以快照固化，回放不使用最新版重算（HB-10）",
    }


def _load_json(text: str | None) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None
