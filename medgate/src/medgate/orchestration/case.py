"""双闸门编排与跨闸门冲突检测（增量 1.10；第 6 轮评审修订版）。

对应 PRD 7.4（L3 编排运行时）、8.3（编排拓扑）、8.6（Handoff 必填字段）、
8.10（双闸门并行与冲突检测）、8.11（可观测性事件）。

第 6 轮评审的根因改动：

  R6-B1  **闸门执行失败不影响案件状态**。此前异常被吞成 `error` 字段，
         `status` 只由冲突决定 → "费用侧整个没跑成"被读成"核完且没问题"。
         现在：闸门失败 → `status=degraded` + `hard_blocks(GATE_ERROR)` +
         `degradation_flags`（PRD 8.8 的容器），并产出 coverage 说明哪些没核。
  R6-B4  **三类冲突都漏了一块**：
         语义冲突只认"支付范围不符"，漏了"目录不符"与"限价不符"；
         数据冲突只比规格，漏了剂量与"对侧缺项"（收了没开 / 开了没收）；
         且两侧按**未归一的原始名称**对齐 —— 现在先归一再对齐。
  R6-B6  线索四要素校验：缺 quote 或 version_triple 的线索**丢弃**（HB-4），
         不降级透传。
  R6-S8  阻断路径也要有 coverage 与两侧依据。
  R6-S7  SQLite 下强制串行（两个会话并发写会 database is locked）；
         1.11 起判定层要写留痕，并行不安全。
  R6-Q5  `run_case(session, case)` 支持传入调用方的会话 → 同一快照；
         不传时自建会话，并做"目录未导入"的显式告警，而不是静默 missing。

跨闸门只交换三种信息（PRD 9.4）：药品成分标识、病例要素、冲突标记本身。
**不做语义传递**——闸门一不读说明书，闸门二不读目录。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select

from ..catalog.version import VersionKey, resolve_version_key
from ..codes import (
    CONFLICT_DATA,
    OUTPUT_DISCLAIMER,
    OUTPUT_DISCLAIMER_SCOPE,
    CONFLICT_SEMANTIC,
    CONFLICT_VERSION,
    DG_CATALOG_UNAVAILABLE,
    DG_DRUG_KB_UNAVAILABLE,
    EVENT_CONFLICT_FLAGGED,
    EVENT_DEGRADE_TRIGGERED,
    EVENT_EVIDENCE_DROPPED,
    HB_EVIDENCE_MISSING,
    HB_VERSION_UNRESOLVED,
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
    STATUS_BLOCKED,
    STATUS_COMPLETED,
    STATUS_DEGRADED,
    STATUS_NEEDS_HUMAN,
)
from ..cost.gate import run_cost_gate
from ..cost.scope import SCOPE_NOT_MATCHED
from ..db import session_scope
from ..drugs.review import CONTRA_OK, review_prescriptions
from ..models import CatalogVersion
from .intake import run_intake

# 费用侧"不支付"的判定集合（PRD 8.10 冲突类型 1）
_NOT_PAID_STATES = {
    "catalog_not_found": "目录不符",
    "scope_not_matched": "支付范围不符",
    "price_over_limit": "限价不符",
}


@dataclass(frozen=True)
class CaseResult:
    """一件业务件的编排结果。"""

    case_id: str = ""
    status: str = STATUS_COMPLETED
    version_key: dict[str, Any] = field(default_factory=dict)
    hard_blocks: tuple[dict[str, Any], ...] = ()
    cost: dict[str, Any] = field(default_factory=dict)
    drug: dict[str, Any] = field(default_factory=dict)
    clues: tuple[dict[str, Any], ...] = ()
    conflicts: tuple[dict[str, Any], ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    governance_backlog: tuple[dict[str, Any], ...] = ()
    degradation_flags: tuple[dict[str, Any], ...] = ()
    cross_gate_flags: tuple[dict[str, Any], ...] = ()
    gate_requirements: tuple[dict[str, Any], ...] = ()
    handoff: dict[str, Any] = field(default_factory=dict)
    audit_ref: str = ""
    dropped_clues: int = 0
    audit_events: tuple[dict[str, Any], ...] = ()
    intake: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "status": self.status,
            "disclaimer": OUTPUT_DISCLAIMER,
            "version_key": self.version_key,
            "hard_blocks": list(self.hard_blocks),
            "cost": self.cost,
            "drug": self.drug,
            "clues": list(self.clues),
            "conflicts": list(self.conflicts),
            "coverage": self.coverage,
            "governance_backlog": list(self.governance_backlog),
            "degradation_flags": list(self.degradation_flags),
            "cross_gate_flags": list(self.cross_gate_flags),
            "gate_requirements": list(self.gate_requirements),
            "handoff": self.handoff,
            "audit_ref": self.audit_ref,
            "dropped_clues": self.dropped_clues,
            "audit_events": list(self.audit_events),
            "intake": dict(self.intake),
        }


def _audit_ref(case_id: str, version_key: VersionKey | None) -> str:
    """审计事件流引用（PRD 8.6 必填）。"""
    if version_key is None:
        return f"AUDIT:{case_id}:UNRESOLVED"
    return f"AUDIT:{case_id}:{version_key.catalog_version}:{version_key.service_date}"


def _run_cost_gate(case: dict[str, Any], version_key: VersionKey) -> dict[str, Any]:
    """闸门一：自己开一个会话，与闸门二互不干扰。"""
    try:
        with session_scope() as session:
            result = run_cost_gate(
                session,
                case.get("lines") or [],
                version_key,
                diagnoses=case.get("diagnoses") or [],
                department=case.get("department"),
            )
            return result.to_dict()
    except Exception as exc:  # noqa: BLE001
        # 汇合条件：闸门失败以「未判定」汇合，不阻断整件（PRD 8.10）
        total = len(case.get("lines") or [])
        return {
            "lines": [],
            "clues": [],
            "coverage": {"total_lines": total, "covered_lines": 0,
                         "clean_lines": 0, "clued_lines": 0,
                         "undetermined_lines": total,
                         "reasons": {f"闸门一执行失败（{type(exc).__name__}）": total}},
            "mapping_backlog": [],
            "governance_backlog": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def _run_drug_gate(case: dict[str, Any], version_key: VersionKey) -> dict[str, Any]:
    """闸门二：自己开一个会话。"""
    try:
        with session_scope() as session:
            result = review_prescriptions(
                session,
                case.get("prescriptions") or [],
                version_key,
                allergies=case.get("allergies"),
                diagnoses=case.get("diagnoses") or [],
                department=case.get("department"),
            )
            return result.to_dict()
    except Exception as exc:  # noqa: BLE001
        total = len(case.get("prescriptions") or [])
        return {
            "prescriptions": [],
            "clues": [],
            "coverage": {"total_prescriptions": total,
                         "covered_prescriptions": 0, "clean_prescriptions": 0,
                         "clued_prescriptions": 0,
                         "undetermined_prescriptions": total,
                         "reasons": {f"闸门二执行失败（{type(exc).__name__}）": total}},
            "governance_backlog": [],
            "ddi": {},
            "error": f"{type(exc).__name__}: {exc}",
        }


def _decimal(value: Any) -> Decimal | None:
    """把剂量转成 Decimal 比较：500 与 500.0 是同一个数（R7-S6）。"""
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _not_paid_state(line: dict[str, Any]) -> str | None:
    """该费用明细是否处于"不支付"状态（PRD 8.10 冲突类型 1）。"""
    if line.get("catalog_match") == "not_found":
        return "catalog_not_found"
    if line.get("scope_state") == SCOPE_NOT_MATCHED:
        return "scope_not_matched"
    if line.get("price_state") == "over_limit":
        return "price_over_limit"
    return None


def _detect_semantic_conflicts(cost: dict[str, Any], drug: dict[str, Any]) -> list[dict[str, Any]]:
    """PRD 8.10 冲突类型 1：目录不支付 + 说明书无禁忌 → 标记为需人工判断。

    **不自动消解**：目录说"不付"、说明书说"能用"，两个结论都成立，
    系统无权替医保办或药师做取舍（PRD 9.4）。

    "不支付"的集合含三种（R6-B4）：目录不符、支付范围不符、限价不符。
    两侧按**归一后的通用名**对齐，不按原始名称字符串。
    """
    conflicts: list[dict[str, Any]] = []
    not_paid = [
        (line, _not_paid_state(line))
        for line in cost.get("lines") or []
        if _not_paid_state(line)
    ]
    if not not_paid:
        return conflicts
    for rx in drug.get("prescriptions") or []:
        states = rx.get("states") or {}
        if states.get("contraindication") != CONTRA_OK:
            continue
        rx_generic = rx.get("generic_name")
        rx_names = {rx.get("name"), rx_generic}
        for line, state in not_paid:
            line_generic = line.get("generic_name")
            line_names = {line.get("name"), line_generic}
            if not (rx_names & line_names):
                continue
            kind = _NOT_PAID_STATES.get(state or "", "不支付")
            conflicts.append({
                "type": CONFLICT_SEMANTIC,
                "subtype": state,
                "subject": line_generic or line.get("name"),
                "detail": f"目录侧判为「{kind}」，说明书侧未发现配伍禁忌；"
                          "两者不自动消解，需人工判断",
                "cost_ref": line.get("line_ref"),
                "drug_ref": rx.get("rx_ref"),
                "cost_evidence": {
                    "line_ref": line.get("line_ref"),
                    "catalog_match": line.get("catalog_match"),
                    "scope_state": line.get("scope_state"),
                    "price_state": line.get("price_state"),
                },
                "drug_evidence": {
                    "rx_ref": rx.get("rx_ref"),
                    "contraindication_state": states.get("contraindication"),
                    "label_version": rx.get("label_version"),
                },
            })
    return conflicts


def _detect_data_conflicts(cost: dict[str, Any], drug: dict[str, Any]) -> list[dict[str, Any]]:
    """PRD 8.10 冲突类型 2：处方与费用明细的药品/剂量/规格不一致 → 要求补件。

    三类（R6-B4）：规格不一致、剂量不一致、**对侧缺项**（收了没开 / 开了没收）。
    两侧按归一后的通用名对齐。
    """
    conflicts: list[dict[str, Any]] = []
    cost_by_generic: dict[str, list[dict[str, Any]]] = {}
    for line in cost.get("lines") or []:
        # 非药品行（服务项目 / 耗材 / 诊断类编码）**不参与**对侧比对：
        # 服务项目本来就没有对应的药品处方，拿它去比"处方里有没有这个药"
        # 必然报"收了没开"——这是彻底的误报（R10-B4）。
        if not line.get("drug_like", True):
            continue
        key = line.get("generic_name") or line.get("name") or ""
        cost_by_generic.setdefault(key, []).append(line)

    rx_by_generic: dict[str, list[dict[str, Any]]] = {}
    for rx in drug.get("prescriptions") or []:
        key = rx.get("generic_name") or rx.get("name") or ""
        rx_by_generic.setdefault(key, []).append(rx)

    for key, lines in cost_by_generic.items():
        for line in lines:
            for rx in rx_by_generic.get(key, []):
                line_spec = (line.get("spec") or "").strip()
                rx_spec = (rx.get("spec") or "").strip()
                if line_spec and rx_spec and line_spec != rx_spec:
                    conflicts.append({
                        "type": CONFLICT_DATA,
                        "subtype": "spec_mismatch",
                        "subject": key,
                        "detail": f"费用明细规格「{line_spec}」与处方规格「{rx_spec}」不一致，要求补件核对",
                        "cost_ref": line.get("line_ref"),
                        "drug_ref": rx.get("rx_ref"),
                        "cost_evidence": {"line_ref": line.get("line_ref"), "spec": line_spec},
                        "drug_evidence": {"rx_ref": rx.get("rx_ref"), "spec": rx_spec},
                    })
                line_dose = line.get("dose")
                rx_dose = rx.get("dose")
                # 只在**同一剂量口径**下比较（single vs daily 不可比，R7-S6）
                same_basis = (line.get("dose_basis") or "") == (rx.get("dose_basis") or "")
                if (line_dose is not None and rx_dose is not None and same_basis
                        and _decimal(line_dose) != _decimal(rx_dose)):
                        conflicts.append({
                            "type": CONFLICT_DATA,
                            "subtype": "dose_mismatch",
                            "subject": key,
                            "detail": f"费用明细剂量「{line_dose}」与处方剂量「{rx_dose}」不一致，要求补件核对",
                            "cost_ref": line.get("line_ref"),
                            "drug_ref": rx.get("rx_ref"),
                            "cost_evidence": {"line_ref": line.get("line_ref"), "dose": str(line_dose)},
                            "drug_evidence": {"rx_ref": rx.get("rx_ref"), "dose": str(rx_dose)},
                        })

    # 对侧缺项：处方开了但没收费 / 收费了但无处方
    #
    # **只有对侧确实有数据时才算"缺项"**（PRD 8.10 冲突类型 2 的定义是
    # 「处方要素与费用明细中的药品/剂量不一致」——不一致要两方都在场才能比）。
    #
    # 此前不区分"对侧没有这条"与"对侧根本没有数据"：一侧为空时，
    # 另一侧的**每一条**都被报成"收了没开 / 开了没收"。后果有三：
    #   1. 纯费用件（只有收费明细、无处方）凭空产生 N 处数据冲突，
    #      逼双岗为不存在的冲突各签一次 cross 才准归档；
    #   2. 纯用药件（只有处方、无收费明细）同样；
    #   3. **服务项目**（静脉输液等）本来就没有药品处方，
    #      每笔服务项目收费都被报成"收了没开"——这是彻底的误报。
    #
    # 一侧为空不是"不一致"，而是"没有数据可比"——
    # 与 R4-B2「没有数据不等于不符合」同源：它该走未判定 / 补件，
    # 不该冒充跨闸门冲突。
    if rx_by_generic:
        for key, lines in cost_by_generic.items():
            if key not in rx_by_generic:
                for line in lines:
                    conflicts.append({
                        "type": CONFLICT_DATA,
                        "subtype": "missing_in_prescription",
                        "subject": key,
                        "detail": "费用明细中的药品在处方中不存在（收了没开），要求补件核对",
                        "cost_ref": line.get("line_ref"),
                        "drug_ref": None,
                        "cost_evidence": {"line_ref": line.get("line_ref"), "name": line.get("name")},
                        "drug_evidence": None,
                    })
    if cost_by_generic:
        for key, rxs in rx_by_generic.items():
            if key not in cost_by_generic:
                for rx in rxs:
                    conflicts.append({
                        "type": CONFLICT_DATA,
                        "subtype": "missing_in_fee",
                        "subject": key,
                        "detail": "处方中的药品在费用明细中不存在（开了没收），要求补件核对",
                        "cost_ref": None,
                        "drug_ref": rx.get("rx_ref"),
                        "cost_evidence": None,
                        "drug_evidence": {"rx_ref": rx.get("rx_ref"), "name": rx.get("name")},
                    })
    return conflicts


def _merge_clues(cost: dict[str, Any], drug: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """合并两闸门线索：按 分组 → 置信度 排序，保留主体键。

    HB-4：缺 quote 或 version_triple 的线索**丢弃**并计数，不降级透传。
    """
    merged = list(cost.get("clues") or []) + list(drug.get("clues") or [])
    dropped = 0
    kept: list[dict[str, Any]] = []
    for clue in merged:
        if not (clue.get("quote") or "").strip() or not clue.get("version_triple"):
            dropped += 1
            continue
        kept.append(clue)
    from ..codes import GROUP_ADVISORY, GROUP_CANDIDATE, GROUP_VIOLATION

    order = {GROUP_VIOLATION: 0, GROUP_CANDIDATE: 1, GROUP_ADVISORY: 2}
    kept.sort(key=lambda c: (
        order.get(c.get("group", GROUP_ADVISORY), 3),
        -float(c.get("confidence") or 0),
        str(c.get("subject_ref") or ""),
    ))
    return kept, dropped


def _gate_requirements(clues: list[dict[str, Any]], conflicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """PRD 8.6：需要哪个人工闸门、哪个角色（FR-GATE-01）。"""
    requirements: list[dict[str, Any]] = []
    cost_clues = [c for c in clues if c.get("subject_type") == "fee_line"]
    drug_clues = [c for c in clues if c.get("subject_type") in ("prescription", "drug_pair")]
    if cost_clues:
        requirements.append({
            "gate": "cost", "role": ROLE_COST_REVIEWER,
            "reason": f"费用侧 {len(cost_clues)} 条线索需医保办签核",
        })
    if drug_clues:
        requirements.append({
            "gate": "drug", "role": ROLE_CLINICAL_PHARMACIST,
            "reason": f"用药侧 {len(drug_clues)} 条线索需药师签核",
        })
    if conflicts:
        requirements.append({
            "gate": "cross", "role": f"{ROLE_COST_REVIEWER} + {ROLE_CLINICAL_PHARMACIST}",
            "reason": f"跨闸门冲突 {len(conflicts)} 处需双岗共同判断",
        })
    return requirements


def _evidence_refs(clues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """线索 → 证据引用（四要素 + 分类信息）。

    HB-4 只要求 `rule_id` / `quote` / `source_ref` / `version_triple` 四要素齐备，
    缺一即丢弃。这里在四要素之外**附加**分类与判定元数据：
    没有它们，审核台只能看到"有线索"，看不到"这是违规还是提示"、
    "依据的是哪条规则（台账号）"、"为什么被降级为未判定"。
    """
    return [
        {
            "rule_id": clue.get("rule_code"),
            "quote": clue.get("quote"),
            "source_ref": clue.get("source_ref"),
            "version_triple": clue.get("version_triple"),
            "evidence_version": clue.get("evidence_version"),
            "subject_type": clue.get("subject_type"),
            "subject_ref": clue.get("subject_ref"),
            # 以下为附加分类信息（不影响 HB-4 四要素判定）
            "category": clue.get("category"),
            "group": clue.get("group"),
            "confidence": clue.get("confidence"),
            "undetermined_reason": clue.get("undetermined_reason"),
            "rule_namespace": clue.get("rule_namespace"),
            "rule_official_no": clue.get("rule_official_no"),
            "rule_dsl_hit": clue.get("rule_dsl_hit"),
            "rule_conflict": clue.get("rule_conflict"),
            "rule_binding": clue.get("rule_binding"),
        }
        for clue in clues
    ]


def _build_handoff(
    case_id: str, version_key: dict[str, Any], clues: list[dict[str, Any]],
    coverage: dict[str, Any], conflicts: list[dict[str, Any]],
    degradation_flags: list[dict[str, Any]], gate_requirements: list[dict[str, Any]],
    audit_ref: str, open_questions: list[str],
) -> dict[str, Any]:
    """PRD 8.6 Handoff 契约：必填字段齐形。"""
    return {
        "case_id": case_id,
        "from_agent": "orchestration.harness",
        "to_agent": "human.gate",
        "stage_from": "MERGING",
        "stage_to": "REVIEWING",
        "version_key": version_key,
        "clue_ids": [f"{c.get('subject_type')}:{c.get('subject_ref')}" for c in clues],
        "coverage_report": coverage,
        "evidence_refs": _evidence_refs(clues),
        "cross_gate_flags": list(conflicts),
        "gate_requirements": list(gate_requirements),
        # FR-COST-06：口径声明随结果一起输出，而不是只写在文档里
        "disclaimer": OUTPUT_DISCLAIMER,
        "undetermined_disclaimer": OUTPUT_DISCLAIMER_SCOPE,
        "open_questions": list(open_questions),
        "degradation_flags": list(degradation_flags),
        "audit_ref": audit_ref,
    }


def _is_sqlite() -> bool:
    try:
        from ..config import get_settings
        return bool(get_settings().is_sqlite)
    except Exception:  # noqa: BLE001
        return True


def _blocked_coverage(
    *,
    lines: list[dict[str, Any]],
    prescriptions: list[dict[str, Any]],
    reason: str,
) -> dict[str, Any]:
    """阻断路径的覆盖率结构。

    必须与正常路径**同形**：正常路径的 coverage 是
    `{"cost": {...}, "drug": {...}, ...}`，下游（评测器的"未判定"判定、
    界面展示）都按这个形状读。

    此前阻断路径返回的是**平铺**结构（顶层直接有 undetermined_lines），
    于是读子结构的代码在阻断路径上读不到 → 同一缺陷在阻断路径上原样存在
    （R10-B3）。这里统一成嵌套结构，两条路径形状一致。
    """
    line_count = len(lines)
    rx_count = len(prescriptions)
    return {
        "cost": {
            "total_lines": line_count,
            "covered_lines": 0,
            "undetermined_lines": line_count,
            "clued_lines": 0,
            "clean_lines": 0,
            "reasons": {reason: line_count} if line_count else {},
        },
        "drug": {
            "total_prescriptions": rx_count,
            "covered_prescriptions": 0,
            "undetermined_prescriptions": rx_count,
            "reasons": {reason: rx_count} if rx_count else {},
        },
        "total_lines": line_count,
        "total_prescriptions": rx_count,
        "covered_lines": 0,
        "undetermined_lines": line_count,
        "covered_prescriptions": 0,
        "undetermined_prescriptions": rx_count,
        "reason": reason,
    }


def run_case(
    case: dict[str, Any],
    *,
    session=None,
    parallel: bool = True,
) -> CaseResult:
    """编排一件业务件：版本键 → 双闸门（并行）→ 冲突检测 → 汇合。

    `case` 的字段：
      case_id / region / service_date / lines / prescriptions / allergies /
      diagnoses / declared_catalog_version（可选，案件内嵌的版本声明）

    `session`：传入调用方的会话 → 两闸门与版本键共用**同一快照**（串行执行）。
    不传时自建会话：SQLite 强制串行（R6-S7），其他库可并行。
    自建会话时**调用方的未提交数据不可见**——必须先提交。
    """
    case_id = str(case.get("case_id") or "CASE")
    region = str(case.get("region") or "")
    service_date = str(case.get("service_date") or "")
    hard_blocks: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    degradation_flags: list[dict[str, Any]] = []

    def _resolve(sess) -> VersionKey:
        return resolve_version_key(sess, region, service_date)

    def _catalog_count(sess) -> int:
        return int(sess.scalar(select(func.count()).select_from(CatalogVersion)) or 0)

    # --- 受理与要素抽取（增量 1.19，PRD 10.1 第 2 步）---
    # 模型只抽要素，不出结论；抽出来的要素进闸门后仍由确定性规则判定。
    # 没有原始材料 / 模型未启用时，本步骤不做任何事，链路与之前完全一致。
    has_material = bool(str(case.get("raw_material") or "").strip())
    if has_material and session is not None:
        intake_result = run_intake(case, session=session, case_id=case_id)
    elif has_material:
        with session_scope() as probe_intake:
            intake_result = run_intake(case, session=probe_intake, case_id=case_id)
    else:
        # 没有原始材料 → 抽取这一步整体跳过（status=skipped），
        # 案件链路与"没有这一层"时完全一致。
        intake_result = run_intake(case, session=None, case_id=case_id)
    if intake_result is not None:
        case = dict(case)
        case["prescriptions"] = list(intake_result.prescriptions)
        case["diagnoses"] = list(intake_result.diagnoses)
        degradation_flags.extend(intake_result.degradation_flags)

    if session is not None:
        version_key = _resolve(session)
        catalog_count = _catalog_count(session)
        cost = _run_cost_gate_shared(session, case, version_key)
        drug = _run_drug_gate_shared(session, case, version_key)
    else:
        with session_scope() as probe:
            version_key = _resolve(probe)
            catalog_count = _catalog_count(probe)
        if catalog_count == 0:
            # R6-Q5②：目录都没导，不能静默"查不到"
            hard_blocks.append({
                "code": HB_VERSION_UNRESOLVED,
                "reason": "医保目录尚未导入（版本登记表为空），无法解析版本键",
                "candidates": [],
            })
            return CaseResult(
                case_id=case_id, status=STATUS_BLOCKED,
                version_key=version_key.to_dict(), hard_blocks=tuple(hard_blocks),
                audit_ref=_audit_ref(case_id, version_key),
                coverage=_blocked_coverage(
                    lines=case.get("lines") or [],
                    prescriptions=case.get("prescriptions") or [],
                    reason="医保目录未导入，费用侧与用药侧均未核",
                ),
                intake=(intake_result.to_dict() if intake_result is not None else {}),
            )
        if parallel and not _is_sqlite():
            with ThreadPoolExecutor(max_workers=2) as pool:
                cost_future = pool.submit(_run_cost_gate, case, version_key)
                drug_future = pool.submit(_run_drug_gate, case, version_key)
                cost = cost_future.result()
                drug = drug_future.result()
        else:
            cost = _run_cost_gate(case, version_key)
            drug = _run_drug_gate(case, version_key)

    if not version_key.resolved:
        # HB-1：版本不可唯一解析 → 不进入判定（不得降级放行）
        hard_blocks.append({
            "code": HB_VERSION_UNRESOLVED,
            "reason": version_key.blocked_reason or "版本无法唯一解析",
            "candidates": list(version_key.catalog_candidates),
        })
        return CaseResult(
            case_id=case_id, status=STATUS_BLOCKED,
            version_key=version_key.to_dict(), hard_blocks=tuple(hard_blocks),
            audit_ref=_audit_ref(case_id, version_key),
            coverage=_blocked_coverage(
                lines=case.get("lines") or [],
                prescriptions=case.get("prescriptions") or [],
                reason="版本键无法唯一解析（HB-1），两闸门均未执行",
            ),
            intake=(intake_result.to_dict() if intake_result is not None else {}),
        )

    declared = str(case.get("declared_catalog_version") or "").strip()
    if declared and declared != version_key.catalog_version:
        # PRD 8.10 冲突类型 3：版本声明冲突 → 标记并硬阻断（R6-Q3 决策 ①）
        conflicts.append({
            "type": CONFLICT_VERSION,
            "subtype": "declared_catalog_version",
            "subject": version_key.catalog_version or "",
            "detail": f"案件声明的目录版本「{declared}」与编排器解析出的"
                      f"「{version_key.catalog_version}」不一致，需人工确认",
            "cost_ref": None, "drug_ref": None,
            "cost_evidence": {"declared_catalog_version": declared},
            "drug_evidence": {"resolved_catalog_version": version_key.catalog_version},
        })
        hard_blocks.append({
            "code": HB_VERSION_UNRESOLVED,
            "reason": f"案件声明的目录版本「{declared}」与解析结果"
                      f"「{version_key.catalog_version}」冲突，已阻断",
            "candidates": [declared, version_key.catalog_version or ""],
        })
        coverage = _blocked_coverage(
            lines=case.get("lines") or [],
            prescriptions=case.get("prescriptions") or [],
            reason="版本声明冲突（HB-1），两闸门均未执行",
        )
        audit_ref = _audit_ref(case_id, version_key)
        return CaseResult(
            case_id=case_id, status=STATUS_BLOCKED,
            version_key=version_key.to_dict(), hard_blocks=tuple(hard_blocks),
            conflicts=tuple(conflicts), coverage=coverage, audit_ref=audit_ref,
            cross_gate_flags=tuple(conflicts),
            handoff=_build_handoff(case_id, version_key.to_dict(), [], coverage,
                                   conflicts, [], [], audit_ref,
                                   ["版本声明冲突，需人工确认"]),
            intake=(intake_result.to_dict() if intake_result is not None else {}),
        )

    # --- 闸门失败：必须影响案件状态（R6-B1）---
    if cost.get("error"):
        # PRD 8.8 DG-2：目录检索不可用 → 费用侧降级为"仅编码有效性 + 未判定"
        degradation_flags.append({
            "code": DG_CATALOG_UNAVAILABLE, "scope": "cost_gate",
            "reason": f"费用侧执行失败：{cost['error']}",
        })
        hard_blocks.append({
            "code": "GATE_ERROR",
            "reason": f"费用侧执行失败：{cost['error']}",
            "candidates": [],
        })
    if drug.get("error"):
        # PRD 8.8 DG-1：说明书/DDI 检索不可用 → 用药侧降级为子集 + 未判定
        degradation_flags.append({
            "code": DG_DRUG_KB_UNAVAILABLE, "scope": "drug_gate",
            "reason": f"用药侧执行失败：{drug['error']}",
        })
        hard_blocks.append({
            "code": "GATE_ERROR",
            "reason": f"用药侧执行失败：{drug['error']}",
            "candidates": [],
        })

    conflicts.extend(_detect_semantic_conflicts(cost, drug))
    conflicts.extend(_detect_data_conflicts(cost, drug))
    clues, dropped = _merge_clues(cost, drug)

    # 已被申诉撤销的线索（FR-APPEAL-04）：标记出来并从"现行线索"里剔除，
    # 否则界面仍会把它当现行线索展示
    from .appeal import withdrawn_clues

    if session is not None:
        revoked = withdrawn_clues(session, case_id)
    else:
        with session_scope() as probe:
            revoked = withdrawn_clues(probe, case_id)
    if revoked:
        active: list[dict[str, Any]] = []
        for clue in clues:
            ref = f"{clue.get('subject_type')}:{clue.get('subject_ref')}"
            if ref in revoked:
                clue = {**clue, "withdrawn": True, "withdrawn_reason": revoked[ref]}
            else:
                active.append(clue)
        clues = active

    governance = list(cost.get("governance_backlog") or []) + list(
        drug.get("governance_backlog") or []
    )
    # 要素缺失（DG-4）进治理待办 → 人工走补件
    if intake_result is not None:
        governance.extend(intake_result.governance)
    # 用药侧降级（DDI / 说明书库不可用）
    drug_coverage = drug.get("coverage") or {}
    if not (drug_coverage.get("ddi_libraries") or []):
        degradation_flags.append({
            "code": DG_DRUG_KB_UNAVAILABLE, "scope": "drug_gate",
            "reason": "DDI 库未导入或当天无生效库版本，相互作用整块未判定",
        })

    coverage = {
        "cost": cost.get("coverage") or {},
        "drug": drug_coverage,
        "total_lines": len(case.get("lines") or []),
        "total_prescriptions": len(case.get("prescriptions") or []),
        "total_clues": len(clues),
        "violation_clues": sum(1 for c in clues if c.get("group") == "violation"),
        "advisory_clues": sum(1 for c in clues if c.get("group") == "advisory"),
        "candidate_clues": sum(1 for c in clues if c.get("group") == "candidate"),
        "conflict_count": len(conflicts),
        "governance_count": len(governance),
        "degradation_count": len(degradation_flags),
        "dropped_clues": dropped,
        "data_gap_count": len(governance),
        # 要素缺失条数（DG-4）：受理页要显示"哪些要素没抽到、要补件"
        "extraction_missing": len(intake_result.missing_elements) if intake_result else 0,
        # 台账接线摘要（R10-B1）：判定层用了哪条台账规则、哪些族还没发布
        "rule_binding": {
            "cost": cost.get("rule_binding") or {},
            "drug": drug.get("rule_binding") or {},
        },
    }

    if hard_blocks:
        status = STATUS_DEGRADED if degradation_flags else STATUS_BLOCKED
    elif conflicts:
        status = STATUS_NEEDS_HUMAN
    else:
        status = STATUS_COMPLETED

    audit_ref = _audit_ref(case_id, version_key)
    gate_requirements = _gate_requirements(clues, conflicts)
    open_questions = [c["detail"] for c in conflicts] + [
        g.get("reason", "") for g in governance[:10] if g.get("reason")
    ]
    handoff = _build_handoff(case_id, version_key.to_dict(), clues, coverage,
                             conflicts, degradation_flags, gate_requirements,
                             audit_ref, open_questions)

    events = []
    if conflicts:
        events.append({"event": EVENT_CONFLICT_FLAGGED, "case_id": case_id,
                       "count": len(conflicts)})
    if degradation_flags:
        events.append({"event": EVENT_DEGRADE_TRIGGERED, "case_id": case_id,
                       "flags": [f["code"] for f in degradation_flags]})
    if dropped:
        events.append({"event": EVENT_EVIDENCE_DROPPED, "case_id": case_id,
                       "reason": HB_EVIDENCE_MISSING, "count": dropped})

    return CaseResult(
        case_id=case_id,
        status=status,
        version_key=version_key.to_dict(),
        hard_blocks=tuple(hard_blocks),
        cost=cost,
        drug=drug,
        clues=tuple(clues),
        conflicts=tuple(conflicts),
        coverage=coverage,
        governance_backlog=tuple(governance),
        degradation_flags=tuple(degradation_flags),
        cross_gate_flags=tuple(conflicts),
        gate_requirements=tuple(gate_requirements),
        handoff=handoff,
        audit_ref=audit_ref,
        dropped_clues=dropped,
        audit_events=tuple(events),
        intake=(intake_result.to_dict() if intake_result is not None else {}),
    )


def _run_cost_gate_shared(session, case: dict[str, Any], version_key: VersionKey) -> dict[str, Any]:
    """闸门一：复用调用方的会话（同一快照）。"""
    try:
        return run_cost_gate(
            session, case.get("lines") or [], version_key,
            diagnoses=case.get("diagnoses") or [],
            department=case.get("department"),
        ).to_dict()
    except Exception as exc:  # noqa: BLE001
        total = len(case.get("lines") or [])
        return {
            "lines": [], "clues": [],
            "coverage": {"total_lines": total, "covered_lines": 0,
                         "clean_lines": 0, "clued_lines": 0,
                         "undetermined_lines": total,
                         "reasons": {f"闸门一执行失败（{type(exc).__name__}）": total}},
            "mapping_backlog": [], "governance_backlog": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def _run_drug_gate_shared(session, case: dict[str, Any], version_key: VersionKey) -> dict[str, Any]:
    """闸门二：复用调用方的会话（同一快照）。"""
    try:
        return review_prescriptions(
            session, case.get("prescriptions") or [], version_key,
            allergies=case.get("allergies"),
            diagnoses=case.get("diagnoses") or [],
            department=case.get("department"),
        ).to_dict()
    except Exception as exc:  # noqa: BLE001
        total = len(case.get("prescriptions") or [])
        return {
            "prescriptions": [], "clues": [],
            "coverage": {"total_prescriptions": total,
                         "covered_prescriptions": 0, "clean_prescriptions": 0,
                         "clued_prescriptions": 0,
                         "undetermined_prescriptions": total,
                         "reasons": {f"闸门二执行失败（{type(exc).__name__}）": total}},
            "governance_backlog": [], "ddi": {},
            "error": f"{type(exc).__name__}: {exc}",
        }
