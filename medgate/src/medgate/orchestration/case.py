"""双闸门编排与跨闸门冲突检测（增量 1.10）。

对应 PRD 7.4（L3 编排运行时）、8.3（编排拓扑）、8.10（双闸门并行与冲突检测）：

  · **并行**：单件内两闸门并行执行，各用各的会话；
  · **汇合**：两闸门均返回线索集或降级声明；任一闸门异常 → 该闸门以「未判定」汇合，
    不让一个闸门的失败拖垮整件；
  · **硬阻断**：版本不可唯一解析（HB-1）时**不进入判定**，直接返回阻断结果；
  · **冲突不自动消解**（PRD 8.10）：跨闸门矛盾全部标记为「跨闸门问题」，
    独立于普通线索计数，交双岗复核处理。

跨闸门只交换三种信息（PRD 9.4）：药品成分标识、病例要素、冲突标记本身。
**不做语义传递**——闸门一不读说明书，闸门二不读目录。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..catalog.version import VersionKey, resolve_version_key
from ..codes import GROUP_ADVISORY, GROUP_CANDIDATE, GROUP_VIOLATION
from ..cost.gate import run_cost_gate
from ..cost.scope import SCOPE_NOT_MATCHED
from ..db import session_scope
from ..drugs.review import CONTRA_OK, review_prescriptions

CONFLICT_SEMANTIC = "语义冲突"
CONFLICT_DATA = "数据冲突"
CONFLICT_VERSION = "版本声明冲突"

STATUS_COMPLETED = "completed"
STATUS_NEEDS_HUMAN = "needs_human"
STATUS_BLOCKED = "blocked"

_GROUP_ORDER = {GROUP_VIOLATION: 0, GROUP_CANDIDATE: 1, GROUP_ADVISORY: 2}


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "status": self.status,
            "version_key": self.version_key,
            "hard_blocks": list(self.hard_blocks),
            "cost": self.cost,
            "drug": self.drug,
            "clues": list(self.clues),
            "conflicts": list(self.conflicts),
            "coverage": self.coverage,
            "governance_backlog": list(self.governance_backlog),
        }


def _run_cost_gate(case: dict[str, Any], version_key: VersionKey) -> dict[str, Any]:
    """闸门一：自己开一个会话，与闸门二互不干扰。"""
    try:
        with session_scope() as session:
            result = run_cost_gate(
                session,
                case.get("lines") or [],
                version_key,
                diagnoses=case.get("diagnoses") or [],
            )
            return result.to_dict()
    except Exception as exc:  # noqa: BLE001
        # 汇合条件：闸门失败以「未判定」汇合，不阻断整件（PRD 8.10）
        return {
            "lines": [],
            "clues": [],
            "coverage": {"total_lines": len(case.get("lines") or []), "covered_lines": 0,
                         "clean_lines": 0, "clued_lines": 0,
                         "undetermined_lines": len(case.get("lines") or []),
                         "reasons": {f"闸门一执行失败（{type(exc).__name__}）": 1}},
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
                allergies=case.get("allergies") or [],
                diagnoses=case.get("diagnoses") or [],
            )
            return result.to_dict()
    except Exception as exc:  # noqa: BLE001
        return {
            "prescriptions": [],
            "clues": [],
            "coverage": {"total_prescriptions": len(case.get("prescriptions") or []),
                         "covered_prescriptions": 0, "clean_prescriptions": 0,
                         "clued_prescriptions": 0,
                         "undetermined_prescriptions": len(case.get("prescriptions") or []),
                         "reasons": {f"闸门二执行失败（{type(exc).__name__}）": 1}},
            "governance_backlog": [],
            "ddi": {},
            "error": f"{type(exc).__name__}: {exc}",
        }


def _detect_semantic_conflicts(cost: dict[str, Any], drug: dict[str, Any]) -> list[dict[str, Any]]:
    """PRD 8.10 冲突类型 1：目录不支付 + 说明书无禁忌 → 标记为需人工判断。

    **不自动消解**：目录说"不付"、说明书说"能用"，两个结论都成立，
    系统无权替医保办或药师做取舍（PRD 9.4）。
    """
    conflicts: list[dict[str, Any]] = []
    not_paid = {
        line["name"]: line for line in cost.get("lines") or []
        if line.get("scope_state") == SCOPE_NOT_MATCHED
    }
    if not not_paid:
        return conflicts
    for rx in drug.get("prescriptions") or []:
        states = rx.get("states") or {}
        if states.get("contraindication") != CONTRA_OK:
            continue
        names = {rx.get("name"), rx.get("generic_name")}
        for line_name, line in not_paid.items():
            if line_name in names:
                conflicts.append({
                    "type": CONFLICT_SEMANTIC,
                    "subject": line_name,
                    "detail": "目录限定支付范围判为不符，但说明书未发现配伍禁忌；"
                              "两者不自动消解，需人工判断",
                    "cost_ref": line.get("line_ref"),
                    "drug_ref": rx.get("rx_ref"),
                })
    return conflicts


def _detect_data_conflicts(cost: dict[str, Any], drug: dict[str, Any]) -> list[dict[str, Any]]:
    """PRD 8.10 冲突类型 2：处方要素与费用明细中的药品/规格不一致 → 要求补件。"""
    conflicts: list[dict[str, Any]] = []
    cost_by_name: dict[str, list[dict[str, Any]]] = {}
    for line in cost.get("lines") or []:
        cost_by_name.setdefault(line.get("name") or "", []).append(line)
    for rx in drug.get("prescriptions") or []:
        key = rx.get("generic_name") or rx.get("name") or ""
        lines = cost_by_name.get(key) or []
        if not lines:
            continue
        rx_spec = (rx.get("spec") or "").strip()
        for line in lines:
            line_spec = (line.get("spec") or "").strip()
            if line_spec and rx_spec and line_spec != rx_spec:
                conflicts.append({
                    "type": CONFLICT_DATA,
                    "subject": key,
                    "detail": f"费用明细规格「{line_spec}」与处方规格「{rx_spec}」不一致，要求补件核对",
                    "cost_ref": line.get("line_ref"),
                    "drug_ref": rx.get("rx_ref"),
                })
    return conflicts


def _merge_clues(cost: dict[str, Any], drug: dict[str, Any]) -> list[dict[str, Any]]:
    """合并两闸门线索：按 分组 → 置信度 排序，保留主体键。"""
    merged = list(cost.get("clues") or []) + list(drug.get("clues") or [])
    merged.sort(key=lambda c: (
        _GROUP_ORDER.get(c.get("group", GROUP_ADVISORY), 3),
        -float(c.get("confidence") or 0),
        str(c.get("subject_ref") or ""),
    ))
    return merged


def run_case(case: dict[str, Any], *, parallel: bool = True) -> CaseResult:
    """编排一件业务件：版本键 → 双闸门并行 → 冲突检测 → 汇合。

    `case` 的字段：
      case_id / region / service_date / lines / prescriptions / allergies /
      diagnoses / declared_catalog_version（可选，案件内嵌的版本声明）
    """
    case_id = str(case.get("case_id") or "CASE")
    region = str(case.get("region") or "")
    service_date = str(case.get("service_date") or "")
    hard_blocks: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    with session_scope() as session:
        version_key = resolve_version_key(session, region, service_date)

    if not version_key.resolved:
        # HB-1：版本不可唯一解析 → 不进入判定（不得降级放行）
        hard_blocks.append({
            "code": "HB-1",
            "reason": version_key.blocked_reason or "版本无法唯一解析",
            "candidates": list(version_key.catalog_candidates),
        })
        return CaseResult(
            case_id=case_id, status=STATUS_BLOCKED,
            version_key=version_key.to_dict(), hard_blocks=tuple(hard_blocks),
        )

    declared = str(case.get("declared_catalog_version") or "").strip()
    if declared and declared != version_key.catalog_version:
        # PRD 8.10 冲突类型 3：版本声明冲突 → 标记并要求人工确认，必要时硬阻断
        conflicts.append({
            "type": CONFLICT_VERSION,
            "subject": version_key.catalog_version or "",
            "detail": f"案件声明的目录版本「{declared}」与编排器解析出的"
                      f"「{version_key.catalog_version}」不一致，需人工确认",
            "cost_ref": None,
            "drug_ref": None,
        })
        hard_blocks.append({
            "code": "HB-1",
            "reason": f"案件声明的目录版本「{declared}」与解析结果"
                      f"「{version_key.catalog_version}」冲突，已阻断",
            "candidates": [declared, version_key.catalog_version or ""],
        })
        return CaseResult(
            case_id=case_id, status=STATUS_BLOCKED,
            version_key=version_key.to_dict(), hard_blocks=tuple(hard_blocks),
            conflicts=tuple(conflicts),
        )

    if parallel:
        with ThreadPoolExecutor(max_workers=2) as pool:
            cost_future = pool.submit(_run_cost_gate, case, version_key)
            drug_future = pool.submit(_run_drug_gate, case, version_key)
            cost = cost_future.result()
            drug = drug_future.result()
    else:
        cost = _run_cost_gate(case, version_key)
        drug = _run_drug_gate(case, version_key)

    conflicts.extend(_detect_semantic_conflicts(cost, drug))
    conflicts.extend(_detect_data_conflicts(cost, drug))
    clues = _merge_clues(cost, drug)

    governance = list(cost.get("governance_backlog") or []) + list(
        drug.get("governance_backlog") or []
    )
    coverage = {
        "cost": cost.get("coverage") or {},
        "drug": drug.get("coverage") or {},
        "total_clues": len(clues),
        "violation_clues": sum(1 for c in clues if c.get("group") == GROUP_VIOLATION),
        "advisory_clues": sum(1 for c in clues if c.get("group") == GROUP_ADVISORY),
        "candidate_clues": sum(1 for c in clues if c.get("group") == GROUP_CANDIDATE),
        "conflict_count": len(conflicts),
        "governance_count": len(governance),
    }
    status = STATUS_NEEDS_HUMAN if conflicts else STATUS_COMPLETED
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
    )
