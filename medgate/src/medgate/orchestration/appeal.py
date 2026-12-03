"""申诉复核与证据包（增量 1.12；第 7 轮评审修订版）。

对应 PRD 6.5 FR-APPEAL-01~05、8.9 申诉回环（A1~A7）、8.7 HB-7 / HB-10。

第 7 轮评审指出的根因，这一版改在根上：

  R7-B5 **用药侧线索无法完成申诉**：『编码』层原先写死只从 `raw["lines"]` 里
         匹配 `fee_line:<line_ref>`，处方与药对线索永远取不到 → 永久 HB-7 阻断。
         现在六层按**主体类型**分支（LAYER_BUILDERS）。
  R7-B6 **快照与 HB-10 空转**：快照的 clues_json / signoffs_json 从不写入，
         证据包的签核轨迹是实时查库（申诉之后的补签会进包）。
         现在：提交申诉时把当点的线索、目录条目、签核轨迹**全量固化**进快照，
         证据包一律只读快照；HB-10 增加"依据版本是否仍可取到"的真实检查
         （年度换版后旧目录条目被删 → 依据不可复现 → 转人工）。
  R7-S3 提交申诉时校验 clue_id 属于该案件（输入错误不要伪装成数据缺口）。
  R7-S4 复议签核角色必须与线索主体对口（与 HB-9 同构）。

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
    ROLE_RULE_MAINTAINER,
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
    SignerRegistry,
    SignoffRecord,
)

def _actor_roles(session: Session, actor: str) -> list[str]:
    """处理人在签核资格表里登记的角色（与 signoff._actor_roles 同源）。

    这里本地实现一份是为了避免 `orchestration` 包内的循环导入：
    `signoff` 会在运行时用到 `appeal` 的能力。
    """
    from ..models import SignerRegistry

    rows = session.scalars(
        select(SignerRegistry).where(SignerRegistry.actor == actor)
    ).all()
    return [row.role for row in rows]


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


def _load(value: str | None) -> Any:
    if not value:
        return None
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return None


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
    handoff = _load(record.handoff_json) or {}
    clue_ids = list(handoff.get("clue_ids") or [])
    if clue_ids and clue_id not in clue_ids:
        # R7-S3：输入错误要说清楚，不要伪装成数据缺口
        return {"ok": False, "reason": f"该线索不在此案件内（{clue_id}）"}

    appeal = AppealRecord(
        case_id=case_id, clue_id=clue_id, appellant_role=appellant_role,
        reason=reason, expected_action=expected_action,
        status=APPEAL_SUBMITTED, created_at=_now(),
    )
    session.add(appeal)
    record.status = CASE_APPEALED
    record.updated_at = _now()
    session.flush()

    # 快照：把**当点**的线索、目录条目与签核轨迹全量固化（R7-B6①）
    snapshot = AppealSnapshot(
        case_id=case_id,
        version_triple=record.version_triple,
        handoff_json=record.handoff_json,
        clues_json=_dump({
            "clues": handoff.get("evidence_refs") or [],
            "clue_ids": clue_ids,
            "raw": _load(record.raw_json) or {},
            "catalog": _catalog_entries(session, _load(record.raw_json) or {}, handoff),
        }),
        signoffs_json=_dump(_signoff_snapshot(session, case_id)),
        created_at=_now(),
    )
    session.add(snapshot)
    session.add(AuditEvent(
        case_id=case_id, event_type=EVENT_APPEAL_SUBMITTED,
        payload_json=_dump({"appeal_id": appeal.id, "clue_id": clue_id,
                             "appellant_role": appellant_role}),
        created_at=_now(),
    ))
    session.flush()
    return {"ok": True, "appeal_id": appeal.id, "status": appeal.status,
            "snapshot_id": snapshot.id}


def _signoff_snapshot(session: Session, case_id: str) -> list[dict[str, Any]]:
    """当点的签核轨迹（固化，不实时查）。"""
    rows = session.scalars(
        select(SignoffRecord).where(SignoffRecord.case_id == case_id)
        .order_by(SignoffRecord.id)
    ).all()
    return [
        {"gate": row.gate, "role": row.role, "actor": row.actor,
         "conclusion": row.conclusion, "reason": row.reason,
         "round": row.round, "at": row.created_at.isoformat()}
        for row in rows
    ]


def _catalog_entries(
    session: Session, raw: dict[str, Any], handoff: dict[str, Any]
) -> list[dict[str, Any]]:
    """当点的目录条目（通用名 / 目录版本 / 限定支付范围 / 限价公开性）。"""
    from ..models import CatalogEntry

    version = (handoff.get("version_key") or {}).get("catalog_version")
    names = {
        str(line.get("name")) for line in raw.get("lines", []) if line.get("name")
    } | {
        str(rx.get("name")) for rx in raw.get("prescriptions", []) if rx.get("name")
    }
    if not names or not version:
        return []
    rows = session.scalars(
        select(CatalogEntry).where(
            CatalogEntry.catalog_version == version,
            CatalogEntry.generic_name.in_(sorted(names)),
        )
    ).all()
    from ..models import PriceStandard

    out: list[dict[str, Any]] = []
    for row in rows:
        limits = [
            std.limit_price for std in session.scalars(
                select(PriceStandard).where(
                    PriceStandard.catalog_entry_id == row.id,
                    PriceStandard.limit_price.isnot(None),
                ).order_by(PriceStandard.id)
            ).all()
        ]
        out.append({
            "generic_name": row.generic_name,
            "dosage_form": row.dosage_form,
            "spec": row.spec,
            "catalog_version": row.catalog_version,
            "restriction_text": row.restriction_text,
            "class_flag": row.class_flag,
            "price_public": row.price_public,
            # 限价数值也固化：目录改版后仍能复现"当时判的是多少钱"
            "limit_prices": [str(v) for v in limits],
            "source_ref": row.source_ref,
        })
    return out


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


def _evidence_available(
    session: Session, snapshot: AppealSnapshot, payload: dict[str, Any]
) -> tuple[bool, list[str]]:
    """HB-10 的真实检查：快照指向的**依据版本**现在还取得到吗？

    真实场景不是"快照行不见了"（那是我们自己建的），而是**年度换版后
    旧目录条目被删**——此时回放取不到依据，只能转人工。
    """
    from ..models import CatalogEntry

    missing: list[str] = []
    handoff = _load(snapshot.handoff_json) or {}
    version = (handoff.get("version_key") or {}).get("catalog_version")
    for entry in payload.get("catalog") or []:
        found = session.scalars(
            select(CatalogEntry).where(
                CatalogEntry.catalog_version == entry.get("catalog_version"),
                CatalogEntry.generic_name == entry.get("generic_name"),
                CatalogEntry.spec == entry.get("spec"),
            )
        ).first()
        if found is None:
            missing.append(
                f"目录条目 {entry.get('generic_name')}/{entry.get('spec')}"
                f"（{entry.get('catalog_version')}）在当前库中已不可取到"
            )
    if version is None:
        missing.append("快照未记录目录版本，无法确认依据可复现")
    return (not missing), missing


def _build_layers(payload: dict[str, Any], signoffs: list[dict[str, Any]],
                  subject_type: str, subject_ref: str) -> dict[str, Any]:
    """六层证据包（按主体类型分支，R7-B5）。"""
    raw = payload.get("raw") or {}
    clues = payload.get("clues") or []
    clue_ids = payload.get("clue_ids") or []

    # —— 原始记录 ——
    raw_layer: dict[str, Any] = {}
    if subject_type == "fee_line":
        raw_layer = {"lines": raw.get("lines", []), "prescriptions": raw.get("prescriptions", [])}
    elif subject_type == "prescription":
        raw_layer = {"prescriptions": raw.get("prescriptions", []), "lines": raw.get("lines", [])}
    else:
        raw_layer = {"prescriptions": raw.get("prescriptions", []), "lines": raw.get("lines", [])}

    # —— 编码（按主体类型分支）——
    coding_layer: dict[str, Any] = {"subject_type": subject_type}
    if subject_type == "fee_line":
        line = next(
            (row for row in raw.get("lines", []) if row.get("line_ref") == subject_ref), None)
        coding_layer["line"] = line
        coding_layer["chain"] = ["费用明细要素", "院内码", "医保编码", "编码库版本"]
        coding_layer["mapping"] = {
            "local_code": (line or {}).get("local_code"),
            "line_ref": subject_ref,
            "drug_name": (line or {}).get("name"),
        }
    elif subject_type == "prescription":
        coding_layer["prescription"] = next(
            (row for row in raw.get("prescriptions", [])
             if row.get("rx_ref") == subject_ref), None)
        coding_layer["chain"] = ["处方要素", "名称归一", "通用名", "目录条目", "说明书"]
    else:
        coding_layer["prescriptions"] = raw.get("prescriptions", [])
        coding_layer["chain"] = ["处方要素", "名称归一", "药品对", "DDI 库版本"]
        # 药对要定位到**两侧的具体处方**，不能给全量
        pair_refs = [ref for ref in clue_ids if ref.startswith("drug_pair:")]
        coding_layer["drug_pairs"] = [
            {
                "pair": ref,
                "prescriptions": [
                    row for row in raw.get("prescriptions", [])
                    if any(str(row.get("rx_ref")) in ref for _ in (0,))
                ],
            }
            for ref in pair_refs
        ]

    # —— 目录条目 ——
    catalog_layer = {
        "entries": payload.get("catalog") or [],
        "version_key": payload.get("version_key") or {},
    }

    # —— 规则条款 ——
    target = next(
        (ref for ref in clues if ref.get("subject_ref") == subject_ref), {},
    )
    rule_layer = {
        "rule_id": target.get("rule_id"),
        "quote": target.get("quote"),
        "source_ref": target.get("source_ref"),
        "evidence_version": target.get("evidence_version"),
        "version_triple": target.get("version_triple"),
    }

    # —— 判定链路 ——
    chain_layer = {
        "clue_ids": clue_ids,
        "coverage_report": payload.get("coverage_report") or {},
        "states": payload.get("states") or {},
    }

    # —— 人工签核轨迹 ——
    signoff_layer = list(signoffs)

    return {
        LAYER_RAW: raw_layer,
        LAYER_CODING: coding_layer,
        LAYER_CATALOG: catalog_layer,
        LAYER_RULE: rule_layer,
        LAYER_CHAIN: chain_layer,
        LAYER_SIGNOFF: signoff_layer,
    }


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

    payload = _load(snapshot.clues_json) or {}
    signoffs = _load(snapshot.signoffs_json) or []
    handoff = _load(snapshot.handoff_json) or {}
    payload.setdefault("version_key", handoff.get("version_key") or {})
    payload.setdefault("coverage_report", handoff.get("coverage_report") or {})

    # HB-10：快照指向的依据版本现在还取得到吗（真实场景：换版后旧条目被删）
    available, missing_evidence = _evidence_available(session, snapshot, payload)
    if not available:
        appeal.status = APPEAL_REPLAY_UNAVAILABLE
        session.flush()
        return {
            "ok": False,
            "reason": "依据不可复现：" + "；".join(missing_evidence) + "（HB-10），转人工",
            "hard_block": HB_SNAPSHOT_UNAVAILABLE,
            "layers": {}, "missing_layers": list(EVIDENCE_LAYERS),
            "missing_evidence": missing_evidence,
        }

    subject_type, _, subject_ref = appeal.clue_id.partition(":")
    layers = _build_layers(payload, signoffs, subject_type, subject_ref)

    missing: list[str] = []
    if not layers[LAYER_RAW].get("lines") and not layers[LAYER_RAW].get("prescriptions"):
        missing.append(LAYER_RAW)
    coding = layers[LAYER_CODING]
    coding_present = bool(coding.get("line") or coding.get("prescription")
                          or coding.get("prescriptions"))
    if not coding_present:
        missing.append(LAYER_CODING)
    if not layers[LAYER_CATALOG].get("entries"):
        missing.append(LAYER_CATALOG)
    if not layers[LAYER_RULE].get("rule_id") or not layers[LAYER_RULE].get("quote"):
        missing.append(LAYER_RULE)
    if not layers[LAYER_CHAIN].get("clue_ids"):
        missing.append(LAYER_CHAIN)
    if not layers[LAYER_SIGNOFF]:
        missing.append(LAYER_SIGNOFF)

    pack = EvidencePack(
        appeal_id=appeal.id, case_id=appeal.case_id, snapshot_id=snapshot.id,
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
    session.add(
        AuditEvent(
            case_id=appeal.case_id, event_type=EVENT_APPEAL_PACKET,
            payload_json=_dump({"appeal_id": appeal.id, "complete": not missing,
                                 "missing_layers": missing,
                                 "snapshot_id": snapshot.id}),
            created_at=_now(),
        )
    )
    session.flush()
    return {
        "ok": not missing,
        "pack_id": pack.id,
        "snapshot_id": snapshot.id,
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

    # 复议角色必须与线索主体对口（R7-S4，与 HB-9 同构）
    subject_type = appeal.clue_id.partition(":")[0]
    expected_role = SUBJECT_ROLE.get(subject_type)
    if expected_role and decided_role != expected_role:
        return {"ok": False,
                "reason": f"该线索须由「{expected_role}」复议，本次角色为「{decided_role}」",
                "hard_block": "HB-9"}

    # 复议人资格（R10-B7③）：角色必须是**处理人在资格表里的真实角色**。
    # 此前接口把申诉单自身的 required_role 传进来，校验恒真 ——
    # 任何在册账户都能终审（规则维护岗对费用线索判"撤销线索"曾返回 200）。
    actor_roles = _actor_roles(session, decided_by)
    if decided_role not in actor_roles:
        return {"ok": False,
                "reason": (f"处理人「{decided_by}」未登记「{decided_role}」资格，"
                           "不得复议该申诉"),
                "hard_block": "HB-9"}
    if expected_role and expected_role not in actor_roles:
        return {"ok": False,
                "reason": (f"该线索须由「{expected_role}」复议，"
                           f"处理人「{decided_by}」登记的角色为 "
                           f"{'、'.join(actor_roles) or '（无）'}"),
                "hard_block": "HB-9"}

    # 回避：处理人不得是本案原签核人（自己签的案子自己复议 = 形同没复议）
    original_signers = {
        row.actor for row in session.scalars(
            select(SignoffRecord).where(SignoffRecord.case_id == appeal.case_id)
        ).all()
    }
    if decided_by in original_signers:
        return {"ok": False,
                "reason": (f"处理人「{decided_by}」是本案原签核人，"
                           "须回避，由他人复议"),
                "hard_block": "HB-9"}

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
    if decision == APPEAL_CLUE_WITHDRAWN:
        # 撤销线索要真正落到卷宗（FR-APPEAL-04），不只是改案件状态
        withdraw_clue(
            session, appeal.case_id, appeal.clue_id,
            reason=reason or "申诉成立，撤销该线索",
            appeal_id=appeal.id, withdrawn_by=decided_by,
        )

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
                "reason": reason, "snapshot_id": pack.snapshot_id,
                "rule_fix_published": False,   # A6：修正规则不自动发布
            }),
            created_at=_now(),
        )
    )
    session.flush()
    return {"ok": True, "status": appeal.status, "decision": decision,
            "case_status": record.status if record else ""}


def withdraw_clue(
    session: Session,
    case_id: str,
    clue_id: str,
    *,
    reason: str,
    appeal_id: int | None = None,
    withdrawn_by: str | None = None,
) -> dict[str, Any]:
    """把一条线索标记为**已撤销**（FR-APPEAL-04）。

    此前「撤销线索」只改案件状态，那条线索本身还在结果里——
    撤销必须落到卷宗上，否则界面仍会把它当现行线索展示。
    """
    from ..models import WithdrawnClue

    exists = session.scalars(
        select(WithdrawnClue).where(
            WithdrawnClue.case_id == case_id, WithdrawnClue.clue_id == clue_id
        )
    ).first()
    if exists is not None:
        return {"ok": True, "already": True, "clue_id": clue_id}
    session.add(WithdrawnClue(
        case_id=case_id, clue_id=clue_id, appeal_id=appeal_id,
        reason=reason, withdrawn_by=withdrawn_by, withdrawn_at=datetime.now(),
    ))
    session.flush()
    return {"ok": True, "already": False, "clue_id": clue_id}


def withdrawn_clues(session: Session, case_id: str) -> dict[str, str]:
    """该案件已被撤销的线索 → {clue_id: 撤销理由}。"""
    from ..models import WithdrawnClue

    rows = session.scalars(
        select(WithdrawnClue).where(WithdrawnClue.case_id == case_id)
    ).all()
    return {row.clue_id: row.reason or "" for row in rows}


def eligible_reviewers(session: Session, appeal: Any) -> list[dict[str, Any]]:
    """当前**可以裁决**这条申诉的账户（PRD 8.9 A4 + 回避规则）。

    规则：① 角色要与线索主体对口（费用线索 → 医保办）；② **不得是原签核人**（回避）；
    ③ 规则维护岗可代裁（属地配置的兜底）。

    为什么要列出来：最小配置（每岗只有 1 人）时，申诉会**永远无人可裁决**，
    案件停在 APPEAL_PACKET —— 此前这条死路是**静默**的（R11-Q-1'）。
    """
    subject_type = str(appeal.clue_id or "").partition(":")[0]
    expected_role = SUBJECT_ROLE.get(subject_type, "")
    original_signers = {
        row.actor for row in session.scalars(
            select(SignoffRecord).where(SignoffRecord.case_id == appeal.case_id)
        ).all()
    }
    maintainers = [
        row.actor for row in session.scalars(
            select(SignerRegistry).where(SignerRegistry.role == ROLE_RULE_MAINTAINER)
        ).all()
    ]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in session.scalars(select(SignerRegistry)).all():
        if row.role != expected_role or row.actor in original_signers:
            continue
        if row.actor in seen:
            continue
        seen.add(row.actor)
        out.append({"actor": row.actor, "role": row.role})
    for actor in maintainers:
        if actor not in seen:
            seen.add(actor)
            out.append({"actor": actor, "role": ROLE_RULE_MAINTAINER})
    return out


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
        "snapshot_id": pack.snapshot_id if pack else None,
        "required_role": SUBJECT_ROLE.get(appeal.clue_id.partition(":")[0], ""),
        "eligible_reviewers": eligible_reviewers(session, appeal),
    }
