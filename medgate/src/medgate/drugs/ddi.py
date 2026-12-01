"""DDI 相互作用判定（增量 1.9；第 6 轮评审修订版）。

对应 PRD FR-DRUG-01（药物相互作用，含严重程度与机制）、FR-DRUG-02（出处）、
FR-DRUG-05（严重程度分级采用数据自带分级 + 管理策略）、9.3（DDI 关系索引）。

四条纪律：

  1. **只认数据**：两个药之间有没有相互作用、严重到什么程度、有哪些管理策略，
     全部来自 DDI 库。不允许模型凭常识断言"这两个药有相互作用"。
  2. **查不到 ≠ 没有**：`ddi_scope` 记录每个库版本覆盖哪些通用名。
     两个药都在覆盖范围内却查不到规则 → 「无已知相互作用」（已核，无线索）；
     任一药不在覆盖范围内 → **未判定**，进治理待办。
  3. **多库不择一**（R6-B2）：同日命中多个库时按 `ddi_library.priority` 取；
     **同优先级的多个库同时命中 → 未判定**。依据来自哪几库、用了哪一库，
     必须写进线索 detail，否则留痕与回放复原不了当时依据。
  4. **缺依据即不出线索**（HB-4）：规则没有机制原文（quote 为空）时不产出线索，
     降级为未判定 + 治理待办——空原文的违规线索是幻觉。
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.version import VersionKey
from ..codes import (
    DRUG_INTERACTION,
    GOV_DDI_NOT_COVERED,
    GROUP_ADVISORY,
    GROUP_VIOLATION,
    RULE_INTERACTION,
    SUBJECT_DRUG_PAIR,
)
from ..common.time import valid_at
from ..models import (
    SEVERITY_CONTRAINDICATED,
    SEVERITY_FORBIDDEN,
    SEVERITY_MILD,
    SEVERITY_MODERATE,
    SEVERITY_SEVERE,
    DdiLibrary,
    DdiRule,
    DdiScope,
)

# 严重程度 → (线索分组, 置信度)
SEVERITY_PROFILE: dict[str, tuple[str, float]] = {
    SEVERITY_FORBIDDEN: (GROUP_VIOLATION, 0.95),
    SEVERITY_CONTRAINDICATED: (GROUP_VIOLATION, 0.95),
    SEVERITY_SEVERE: (GROUP_VIOLATION, 0.9),
    SEVERITY_MODERATE: (GROUP_ADVISORY, 0.7),
    SEVERITY_MILD: (GROUP_ADVISORY, 0.5),
}

DEFAULT_PRIORITY = 100


@dataclass(frozen=True)
class DdiFinding:
    """一条药品对的相互作用发现。"""

    drug_a: str
    drug_b: str
    severity: str
    mechanism: str | None
    management: str | None
    library_version: str
    source_ref: str | None
    rule_id: int
    effective_from: Any
    effective_to: Any
    all_libraries: tuple[str, ...] = ()
    evidence_version: str | None = None

    @property
    def subject_ref(self) -> str:
        return f"{self.drug_a}+{self.drug_b}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "drug_a": self.drug_a,
            "drug_b": self.drug_b,
            "severity": self.severity,
            "mechanism": self.mechanism,
            "management": self.management,
            "library_version": self.library_version,
            "rule_id": self.rule_id,
            "all_libraries": list(self.all_libraries),
            "evidence_version": self.evidence_version,
            "source_ref": self.source_ref,
            "effective_from": self.effective_from.isoformat() if self.effective_from else None,
            "effective_to": self.effective_to.isoformat() if self.effective_to else None,
        }


def _library_meta(session: Session, day) -> dict[str, dict[str, Any]]:
    """库版本元信息：优先级、生效区间。

    没有 `ddi_library` 登记的库按默认优先级处理（并在治理里提示一次）。
    """
    out: dict[str, dict[str, Any]] = {}
    for row in session.scalars(select(DdiLibrary)).all():
        if valid_at(day, row.effective_from, row.effective_to):
            out[row.library_version] = {
                "priority": row.priority if row.priority is not None else DEFAULT_PRIORITY,
                "effective_from": row.effective_from,
                "effective_to": row.effective_to,
                "declared": True,
                "coverage_complete": bool(row.coverage_complete),
            }
    return out


def _active_libraries(session: Session, day) -> list[str]:
    """当天有生效规则的库版本（按版本名升序，确定性）。"""
    rows = session.scalars(select(DdiRule)).all()
    return sorted({r.library_version for r in rows
                   if valid_at(day, r.effective_from, r.effective_to)})


def _covered_names(session: Session, libraries: list[str], day) -> dict[str, set[str]]:
    """每个库版本**在当天**覆盖的通用名（按 scope 行的生效区间过滤）。"""
    if not libraries:
        return {}
    rows = session.scalars(
        select(DdiScope).where(DdiScope.library_version.in_(libraries))
    ).all()
    out: dict[str, set[str]] = {lib: set() for lib in libraries}
    for row in rows:
        if valid_at(day, row.effective_from, row.effective_to):
            out.setdefault(row.library_version, set()).add(row.generic_name)
    return out


def _corroborated_names(session: Session, libraries: list[str], day) -> dict[str, set[str]]:
    """每个库版本**真正有规则佐证**的通用名（R6-B3②）。

    光在覆盖表里写着不算数——库自己都没提到这个药，凭什么说"查过了没有相互作用"。
    """
    out: dict[str, set[str]] = {lib: set() for lib in libraries}
    if not libraries:
        return out
    for row in session.scalars(select(DdiRule)).all():
        if row.library_version not in out:
            continue
        if not valid_at(day, row.effective_from, row.effective_to):
            continue
        out[row.library_version].add(row.drug_a)
        out[row.library_version].add(row.drug_b)
    return out


def _find_pair_rules(session: Session, pair: tuple[str, str], day) -> list[DdiRule]:
    drug_a, drug_b = pair
    rows = session.scalars(
        select(DdiRule).where(
            ((DdiRule.drug_a == drug_a) & (DdiRule.drug_b == drug_b))
            | ((DdiRule.drug_a == drug_b) & (DdiRule.drug_b == drug_a))
        )
    ).all()
    return [r for r in rows if valid_at(day, r.effective_from, r.effective_to)]


def _evidence_version(library_version: str, meta: dict[str, Any] | None) -> str:
    """DDI 库自己的版本三元组（HB-10：回放要复原当时用的是哪版库）。"""
    if not meta:
        return f"?~?@{library_version}"
    start = meta["effective_from"].isoformat() if meta["effective_from"] else "?"
    end = meta["effective_to"].isoformat() if meta["effective_to"] else "?"
    return f"{start}~{end}@{library_version}"


SEVERITY_RANK = {
    SEVERITY_FORBIDDEN: 5,
    SEVERITY_CONTRAINDICATED: 4,
    SEVERITY_SEVERE: 3,
    SEVERITY_MODERATE: 2,
    SEVERITY_MILD: 1,
}


def _most_severe(per_library: dict[str, DdiRule],
                 meta: dict[str, dict[str, Any]]) -> DdiRule | None:
    """跨库时取**更保守的一侧**（CR-1 / R7-B7）。

    先按严重程度取最高；严重程度相同再按库优先级取最高。
    绝不因为"优先级低的库"而被悄悄降级成提示。
    """
    if not per_library:
        return None
    def _key(item):
        lib, rule = item
        severity = SEVERITY_RANK.get(rule.severity, 0)
        priority = meta.get(lib, {}).get("priority", DEFAULT_PRIORITY)
        # priority 越小越优先，取 max 时用负号
        return (severity, -priority, lib)
    return max(per_library.items(), key=_key)[1]


def _emit_finding(pair, rule, by_library, per_library, conflict_note, triple,
                  resolved_drugs, clues, findings, pair_status, meta,
                  session=None, day=None) -> None:
    """产出一条 DDI 线索（含依据库与分级留痕）。

    注意：计数器由**调用方**累加——int 传进函数里自增不会影响外层。
    """,
    """产出一条 DDI 线索（含依据库与分级留痕）。"""
    # 严重程度 → 处置分组与优先级由**院内策略数据**决定（FR-DRUG-05），
    # 表里没有才回落到代码默认，不阻断判定。
    from .policy import severity_decision

    if session is not None and day is not None:
        decision = severity_decision(session, rule.severity, day)
    else:
        group_default, confidence_default = SEVERITY_PROFILE.get(
            rule.severity, (GROUP_ADVISORY, 0.6))
        decision = None
        group, confidence = group_default, confidence_default
    group, confidence = decision.group, decision.confidence
    meta_version = rule.library_version
    finding = DdiFinding(
        drug_a=pair[0], drug_b=pair[1], severity=rule.severity,
        mechanism=rule.mechanism, management=rule.management,
        library_version=meta_version, source_ref=rule.source_ref,
        rule_id=rule.id,
        effective_from=rule.effective_from, effective_to=rule.effective_to,
        all_libraries=tuple(sorted(by_library)),
        evidence_version=_evidence_version(rule.library_version,
                                           meta.get(rule.library_version)),
    )
    findings.append(finding)
    pair_status[finding.subject_ref] = "checked"
    detail = {
        "drug_a": pair[0],
        "drug_b": pair[1],
        "severity": rule.severity,
        "mechanism": rule.mechanism,
        "management": rule.management,
        "library_version": meta_version,
        "all_libraries": list(finding.all_libraries),
        "library_severities": {lib: r.severity for lib, r in sorted(per_library.items())},
        "chosen_library": meta_version,
        "rule_id": rule.id,
        "effective_from": rule.effective_from.isoformat(),
        "effective_to": rule.effective_to.isoformat(),
        "field": "ddi_rule.mechanism",
        "granularity": "按通用名匹配，未区分剂型（R6-Q1）",
        "severity_policy": decision.to_dict() if decision is not None else None,
        "rx_refs": [rx for rx, name in resolved_drugs
                    if name in (pair[0], pair[1])],
    }
    if conflict_note:
        detail["conflict_note"] = conflict_note
    clues.append({
        "category": DRUG_INTERACTION,
        "rule_code": RULE_INTERACTION,
        "group": group,
        "subject_type": SUBJECT_DRUG_PAIR,
        "subject_ref": finding.subject_ref,
        "quote": (rule.mechanism or "")[:300],
        "source_ref": rule.source_ref or f"ddi_rule（DDI 库 {meta_version}）",
        "version_triple": triple,
        "evidence_version": finding.evidence_version,
        "confidence": confidence,
        "undetermined_reason": None,
        "detail": detail,
    })


def evaluate_ddi(
    session: Session,
    resolved_drugs: list[tuple[str, str]],
    version_key: VersionKey,
) -> dict[str, Any]:
    """对案件内所有药品两两做相互作用判定。

    `resolved_drugs` 是 [(处方号, 通用名)]，通用名须已由名称归一确定；
    归一失败的处方**不参与配对**（拿原名去查等于查了个不存在的东西）。
    """
    day = version_key.service_date
    triple = version_key.version_triple

    names = sorted({name for _rx, name in resolved_drugs if name})
    libraries = _active_libraries(session, day)
    meta = _library_meta(session, day)
    covered = _covered_names(session, libraries, day)
    corroborated = _corroborated_names(session, libraries, day)

    clues: list[dict[str, Any]] = []
    governance: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    findings: list[DdiFinding] = []
    pairs_total = 0
    pairs_checked = 0
    declared_checked = 0      # 靠"库声明覆盖完整"判为已核的药对数
    undetermined_pairs: list[str] = []
    pair_status: dict[str, str] = {}
    seen_governance: set[tuple[str, str]] = set()

    def _undetermined(pair: tuple[str, str], reason: str, hint: str) -> None:
        reasons[reason] = reasons.get(reason, 0) + 1
        undetermined_pairs.append(f"{pair[0]}+{pair[1]}")
        pair_status[f"{pair[0]}+{pair[1]}"] = "undetermined"
        key = (pair[0], pair[1])
        if key not in seen_governance:
            seen_governance.add(key)
            governance.append({
                "category": GOV_DDI_NOT_COVERED,
                "subject": f"{pair[0]}+{pair[1]}",
                "reason": reason,
                "hint": hint,
            })

    if not libraries:
        reason = "当天没有生效的 DDI 库版本，药物相互作用未判定"
        reasons[reason] = reasons.get(reason, 0) + 1
        governance.append({
            "category": GOV_DDI_NOT_COVERED,
            "subject": "（全部药对）",
            "reason": reason,
            "hint": "导入 DDI 规则与库元信息后再复核；未导入时用药侧覆盖不完整",
        })

    for pair in combinations(names, 2):
        pairs_total += 1
        rules = _find_pair_rules(session, pair, day)
        if rules:
            by_library: dict[str, list[DdiRule]] = {}
            for rule in rules:
                by_library.setdefault(rule.library_version, []).append(rule)

            # 同一库内多条规则 → 不得静默择一
            per_library: dict[str, DdiRule] = {}
            for lib, lib_rules in by_library.items():
                distinct = {(r.severity, r.mechanism) for r in lib_rules}
                if len(distinct) > 1:
                    _undetermined(
                        pair,
                        f"药品对（{pair[0]}/{pair[1]}）在同一库内命中多条不一致的规则，未判定",
                        "核对同一库内该药对的规则版本与生效区间",
                    )
                    break
                per_library[lib] = sorted(lib_rules, key=lambda r: (r.effective_from, r.id))[0]
            else:
                # 未登记优先级的库视为"优先级未知"（R7-B7）：
                # 与已登记库并存时无法确定用哪一库 → 未判定，不静默取低优先级的。
                unregistered = sorted(lib for lib in per_library if lib not in meta)
                if unregistered and len(per_library) > 1:
                    _undetermined(
                        pair,
                        f"药品对（{pair[0]}/{pair[1]}）同时命中未登记优先级的 DDI 库"
                        f"（{'/'.join(unregistered)}），无法确定采用哪一库，未判定",
                        "在 ddi_library 中登记这些库版本的优先级",
                    )
                    continue
                if unregistered and len(unregistered) > 1:
                    _undetermined(
                        pair,
                        f"药品对（{pair[0]}/{pair[1]}）命中多个未登记优先级的 DDI 库，未判定",
                        "在 ddi_library 中登记这些库版本的优先级",
                    )
                    continue
                # 同一优先级多库 → 未判定
                ranked = sorted(
                    per_library.items(),
                    key=lambda kv: (meta.get(kv[0], {}).get("priority", DEFAULT_PRIORITY), kv[0]),
                )
                if ranked:
                    top_priority = meta.get(ranked[0][0], {}).get("priority", DEFAULT_PRIORITY)
                    tops = [lib for lib, _ in ranked
                            if meta.get(lib, {}).get("priority", DEFAULT_PRIORITY) == top_priority]
                    if len(tops) > 1:
                        _undetermined(
                            pair,
                            f"药品对（{pair[0]}/{pair[1]}）命中多个同优先级 DDI 库，未判定",
                            "为这些库声明不同的库优先级（ddi_library.priority），或人工裁定采用哪一库",
                        )
                        continue
                # 跨库分级不一致 → 取**更保守的一侧**（CR-1，R7-B7）
                rule = _most_severe(per_library, meta)
                if rule is None:
                    _undetermined(
                        pair,
                        f"药品对（{pair[0]}/{pair[1]}）的规则无法确定严重程度，未判定",
                        "核对规则行的严重程度取值",
                    )
                    continue
                if not (rule.mechanism or "").strip():
                    # HB-4：缺依据原文即不出线索
                    _undetermined(
                        pair,
                        f"药品对（{pair[0]}/{pair[1]}）的规则缺少机制原文，依据不全，未判定",
                        "补录该规则的机制描述与来源出处",
                    )
                    continue
                conflict_note = ""
                if len(per_library) > 1:
                    severities = {lib: r.severity for lib, r in per_library.items()}
                    if len(set(severities.values())) > 1:
                        conflict_note = (
                            "多库分级不一致，按**更保守的一侧**取值（CR-1）："
                            + "；".join(f"{lib}={sev}" for lib, sev in sorted(severities.items()))
                        )
                _emit_finding(
                    pair, rule, by_library, per_library, conflict_note, triple,
                    resolved_drugs, clues, findings, pair_status, meta,
                    session=session, day=day,
                )
                pairs_checked += 1
                continue
            continue
            if not (rule.mechanism or "").strip():
                # HB-4：缺原文即不出线索
                _undetermined(
                    pair,
                    f"药品对（{pair[0]}/{pair[1]}）的规则缺少机制原文，依据不全，未判定",
                    "补录该规则的机制描述与来源出处",
                )
                continue
            group, confidence = SEVERITY_PROFILE.get(rule.severity, (GROUP_ADVISORY, 0.6))

        # 没有规则：区分"库覆盖了且确实没有"与"库没覆盖"
        in_scope_by_rules = [
            lib for lib in libraries
            if pair[0] in covered.get(lib, set()) and pair[1] in covered.get(lib, set())
            and pair[0] in corroborated.get(lib, set()) and pair[1] in corroborated.get(lib, set())
        ]
        # 库声明"覆盖完整"时，"范围内且无规则"就是"已核无相互作用"（R7-Q4 ①）
        in_scope_by_declaration = [
            lib for lib in libraries
            if meta.get(lib, {}).get("coverage_complete")
            and pair[0] in covered.get(lib, set()) and pair[1] in covered.get(lib, set())
        ]
        if in_scope_by_rules or in_scope_by_declaration:
            pairs_checked += 1
            pair_status[f"{pair[0]}+{pair[1]}"] = "checked"
            if in_scope_by_declaration and not in_scope_by_rules:
                declared_checked += 1
            continue
        _undetermined(
            pair,
            f"药品对（{pair[0]}/{pair[1]}）不在 DDI 库覆盖范围内，是否存在相互作用未判定",
            "在 DDI 覆盖范围表中补录该药品，或接入覆盖更完整的库版本",
        )

    return {
        "clues": clues,
        "findings": [f.to_dict() for f in findings],
        "pairs_total": pairs_total,
        "pairs_checked": pairs_checked,
        "pairs_undetermined": pairs_total - pairs_checked,
        "pairs_checked_by_declaration": declared_checked,
        "undetermined_pairs": undetermined_pairs,
        "pair_status": pair_status,
        "reasons": reasons,
        "governance_backlog": governance,
        "libraries": libraries,
    }
