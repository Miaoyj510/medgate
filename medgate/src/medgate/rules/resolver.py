"""规则台账 → 判定层的接线（R10-B1）。

本项目此前有**两套互不相通的规则号**：判定层 14 处 `rule_code` 取自 `codes.py`
的硬编码常量（`COST-LIMIT-003`…），规则台账里的候选规则是 `COST-LIMIT-001`…，
两套号交集只有 2 个。更严重的是台账与判定层**完全脱节**：

  · `cost/gate.py`、`drugs/review.py` 对 `rules/` 零 import；
  · `release()` / `rollback()` 没有 API / CLI 入口 → 生产规则集恒为空；
  · 灰度字段 `scope_type` / `scope_value` 只写不读，"灰度发布"名不副实；
  · 台账形式化出来的 DSL 从不参与真实判定；
  · `release()` 默认 `effective_from = today` → 历史案件回放取不到当时的发布集。

本模块是 R10-B1 的落点：

  · `published_rules()`   —— 当日生效、且落在灰度范围内的发布规则；
  · `resolve_for_check()` —— 按**规则族**解析正式规则号：属地优先、
    同级多候选判歧义并排除（不取第一条）；
  · `bind_clues()`        —— 把台账规则写回线索，并让台账 DSL 参与判定：
    DSL 与内置依据口径不一致时，线索降为未判定（不给拒付结论）并进冲突清单。

取不到台账规则时**回落内置常量**（线索仍可读），但在接线摘要里如实登记
"该族尚无已发布规则"——台账与判定层脱节这件事必须看得见。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from ..codes import (
    GROUP_VIOLATION,
    LIMIT_OVER,
    RULE_CHECK_BY_CATEGORY,
    RULE_FAMILY_BY_CHECK,
    SCOPE_VIOLATION,
)
from .pipeline import Dsl, evaluate_dsl, production_rules
from .registry import resolve_rule_code


@dataclass(frozen=True)
class PublishedRule:
    """一条当日生效的已发布规则（台账 → 判定层的中间表示）。"""

    rule_code: str
    namespace: str
    family: str | None
    classification: str | None
    region_code: str | None
    priority: int
    scope_type: str
    scope_value: str | None
    effective_from: date
    official_no: str | None
    anchors: tuple[str, ...]
    dsl: Dsl | None
    candidate_id: int
    release_id: int
    # --- 原文字段（R11-Z-1）---
    # 此前 PublishedRule 只有编号没有原文，`_rule_quote` 取不到 → 线索 quote 为空串
    # → **案件级按 HB-4 整条丢弃**：门级单测全绿，端到端却"发布前后判定不变"。
    source_clause_text: str | None = None
    rule_name: str | None = None
    source_ref: str | None = None
    # DSL 解析失败的原因（R12-S-6'）：已发布但 DSL 不可求值 = 台账"无法核验却显示已核验"。
    # 解析失败时 dsl=None 且 dsl_error 非空 → 判定层**不采用**这条规则并留痕。
    dsl_error: str | None = None

    def matches_codes(self, codes: Any) -> bool:
        """该规则的锚点是否覆盖本行编码。无锚点 = 适用于全部。"""
        if not self.anchors:
            return True
        wanted = {str(c) for c in (codes or ()) if c}
        return bool(wanted & set(self.anchors))


@dataclass(frozen=True)
class Resolution:
    """某个判定点在某一时点解析到的生产规则。"""

    rule_code: str | None = None
    namespace: str | None = None
    official_no: str | None = None
    rule: PublishedRule | None = None
    reason: str = ""
    ambiguous: bool = False
    candidates: tuple[str, ...] = ()


def _rule_quote(candidate: Any) -> str:
    """台账规则的原文（线索的"依据原文"必须来自规则，不能由判定层编）。

    **不能为空**：HB-4 要求线索带依据原文，缺一即丢弃。
    此前这里取的是 PublishedRule（没有原文字段）→ 恒返回空串，
    台账新产的线索在**案件级**被成建制丢弃（R11-Z-1）。
    """
    return (getattr(candidate, "source_clause_text", None)
            or getattr(candidate, "rule_name", None) or "")


def _rule_source(candidate: Any) -> str:
    return (getattr(candidate, "source_ref", None)
            or "规则台账（rule_candidate）")


def _parse_anchors(raw: str | None) -> tuple[str, ...]:
    """「对应编码」列 → 锚点集合（逗号 / 分号 / 顿号分隔）。"""
    if not raw:
        return ()
    parts = [p.strip() for p in str(raw).replace("；", ",").replace(";", ",")
             .replace("、", ",").split(",")]
    return tuple(p for p in parts if p)


def published_rules(
    session: Session,
    day: date | None = None,
    *,
    department: str | None = None,
) -> list[PublishedRule]:
    """当日生效、且落在灰度范围内的已发布规则。"""
    day = day or date.today()
    out: list[PublishedRule] = []
    # 灰度范围在 production_rules 里就地过滤（R10-B1）
    table = production_rules(session, day, department=department)
    for key, entry in table.items():
        if key == "__ambiguous__":
            continue
        release = entry["release"]
        candidate = entry["candidate"]
        scope_type = release.scope_type or "global"
        dsl: Dsl | None = None
        dsl_error: str | None = None
        if candidate.dsl_json:
            try:
                dsl = Dsl.from_dict(json.loads(candidate.dsl_json))
            except (ValueError, TypeError, KeyError) as exc:
                # 坏 DSL 静默失效 = "已发布却求值不了"（R12-S-6'）。
                # 现在把失败原因带出来，判定层据此不采用并登记未解析。
                dsl = None
                dsl_error = f"DSL 无法解析：{exc}"
        official = resolve_rule_code(session, candidate.rule_code, day)
        out.append(PublishedRule(
            rule_code=candidate.rule_code,
            namespace=candidate.namespace or "CN",
            family=candidate.rule_family,
            classification=candidate.classification,
            region_code=candidate.region_code,
            priority=candidate.priority or 10,
            scope_type=scope_type,
            scope_value=release.scope_value,
            effective_from=release.effective_from,
            official_no=(official or {}).get("official_no"),
            anchors=_parse_anchors(candidate.code_anchors),
            dsl=dsl,
            candidate_id=candidate.id,
            release_id=release.id,
            source_clause_text=candidate.source_clause_text,
            rule_name=candidate.rule_name,
            source_ref=candidate.source_ref,
            dsl_error=dsl_error,
        ))
    return out


def _locality(rule: PublishedRule, region_codes: tuple[str, ...]) -> int:
    """属地优先排序：0 = 属地命中，1 = 国家规则，2 = **其他属地（不可用）**。

    rank 2 不是"垫底候选"，而是**直接排除**：异地增补规则套到本案件上
    就是误拦（R11-Z-9）。
    """
    namespace = rule.namespace or ""
    if namespace.startswith("LOCAL-"):
        parts = namespace.split("-")
        local_region = parts[1] if len(parts) > 1 else ""
        if region_codes and local_region and local_region in region_codes:
            return 0
        if rule.region_code and region_codes and rule.region_code in region_codes:
            return 0
        return 2
    if rule.region_code and region_codes and rule.region_code in region_codes:
        return 0
    return 1


def resolve_for_check(
    session: Session,
    day: date | None = None,
    *,
    family: str,
    codes: Any = None,
    regions: tuple[str, ...] = (),
    department: str | None = None,
) -> Resolution:
    """按规则族解析当日生效的生产规则。

    顺序：台账是否发布 → 锚点是否覆盖本行 → 属地优先 → 同级是否唯一。
    任何一步无法唯一确定，都**不给规则**（宁可回落内置常量并登记未发布）。
    """
    day = day or date.today()
    rules = [r for r in published_rules(session, day, department=department)
             if r.family == family]
    if not rules:
        return Resolution(reason=f"规则族 {family} 尚无已发布的生产规则")
    if codes:
        anchored = [r for r in rules if r.anchors]
        if anchored:
            hit = [r for r in anchored if r.matches_codes(codes)]
            if not hit:
                return Resolution(
                    reason=f"已发布的 {family} 规则均未覆盖本行编码，未唯一确定")
            rules = hit
    # 属地判断用**去掉 "CN" 之后**的结果：`canonical_region_codes` 恒含 "CN"，
    # 此前直接判 `if not region_codes` 是**死代码**，"属地未确认"从未触发（R11-Z-9）。
    region_codes = tuple(r for r in regions if r and r != "CN")
    if not region_codes:
        # 属地不明时不得套用属地增补规则（属地优先的前提是知道属地）
        national = [r for r in rules if not (r.namespace or "").startswith("LOCAL-")]
        if not national:
            return Resolution(reason=f"规则族 {family} 只有属地增补规则，而案件属地未确认")
        rules = national
    ranks = [_locality(r, region_codes) for r in rules]
    # rank 2 = 异地属地 → **直接排除**，不参与排序（R11-Z-9）
    keep = [r for r, k in zip(rules, ranks) if k != 2]
    if not keep:
        return Resolution(
            reason=f"规则族 {family} 的属地增补规则均不适用于本案件属地（{', '.join(region_codes)}）")
    rules = keep
    ranks = [_locality(r, region_codes) for r in rules]
    best = min(ranks)
    group = [r for r, k in zip(rules, ranks) if k == best]
    if len(group) > 1:
        return Resolution(
            reason=f"规则族 {family} 有 {len(group)} 条同级候选，未唯一确定",
            ambiguous=True,
            candidates=tuple(f"{r.rule_code}::{r.namespace}" for r in group),
        )
    rule = group[0]
    if rule.dsl_error:
        # 已发布但 DSL 不可求值（R12-S-6'）：**不给规则**，
        # 否则台账"看起来生效了"却从不参与判定，且零痕迹。
        # 落回内置依据，同时把原因说清楚。
        return Resolution(reason=f"已发布规则的 {rule.dsl_error}，不予采用")
    return Resolution(
        rule_code=rule.rule_code,
        namespace=rule.namespace,
        official_no=rule.official_no,
        rule=rule,
        reason="",
    )


# 台账规则族 → 线索类别。
# 只有**能构造出事实**的族才允许台账直接产出线索；其余族台账只参与
# 规则号接线与口径交叉核对（不凭空造线索）。
FAMILY_CATEGORY: dict[str, str] = {
    "COST-LIMIT": LIMIT_OVER,
    "COST-SCOPE": SCOPE_VIOLATION,
}

# 台账规则族的**触发语义**：
#   "hit"  —— DSL 命中即出线索（限价类：条件成立即违规）
#   "miss" —— DSL **不**命中才出线索（限定支付范围类：DSL 表达的是"满足条件"，
#              条件不满足才是违规）
#
# 此前一律按 "hit" 处理，于是「scope.elements in E-DM-2TYPE」这种
# "病例含该要素 = 合规"的规则，在合规病例上反而出「支付范围不符」误报（R11-Z-2）。
FAMILY_TRIGGER: dict[str, str] = {
    "COST-LIMIT": "hit",
    "COST-SCOPE": "miss",
}


def _ledger_says_violation(
    family: str, dsl_hit: bool, facts: dict[str, Any]
) -> bool | None:
    """台账规则是否认定本行违规。

    返回 None = **无法判定**（例如限定支付范围族里病例要素不可解析 ——
    「没有数据」不等于「不满足」，CR-1）。
    """
    if FAMILY_TRIGGER.get(family, "hit") == "miss":
        if facts.get("scope.resolved") is not True:
            return None
        return not dsl_hit
    return dsl_hit


@dataclass(frozen=True)
class LedgerHit:
    """台账规则在某一费用明细上的命中。"""

    family: str
    rule_code: str
    namespace: str
    official_no: str | None
    subject_ref: str
    quote: str
    source_ref: str
    detail: dict[str, Any] = field(default_factory=dict)


class LedgerEvaluator:
    """台账规则求值器：把已发布规则按行求值。

    · 规则解析（族 → 唯一规则）带缓存，避免每行都去查库；
    · DSL 事实由调用方按行提供（费用侧：line.price / line.unit / line.spec /
      price.limit / scope.elements）；
    · 命中只对 `FAMILY_CATEGORY` 里的族产出线索 —— 台账不得凭空造线索类别。
    """

    def __init__(
        self,
        session: Session,
        *,
        day: date,
        regions: tuple[str, ...] = (),
        department: str | None = None,
    ) -> None:
        self.session = session
        self.day = day
        self.regions = regions
        self.department = department
        self._cache: dict[tuple[str, str], Resolution] = {}

    def resolve(self, family: str, subject_ref: str, codes: Any) -> Resolution:
        key = (family, subject_ref)
        if key not in self._cache:
            self._cache[key] = resolve_for_check(
                self.session, self.day, family=family, codes=codes,
                regions=self.regions, department=self.department,
            )
        return self._cache[key]

    def hits_for_line(
        self,
        family: str,
        subject_ref: str,
        facts: dict[str, Any],
        codes: Any = None,
    ) -> list[LedgerHit]:
        """某一行上，已发布规则的 DSL 是否命中。"""
        category = FAMILY_CATEGORY.get(family)
        if category is None:
            return []
        res = self.resolve(family, subject_ref, codes)
        if res.rule is None or res.rule.dsl is None:
            return []
        try:
            dsl_hit = evaluate_dsl(res.rule.dsl, facts)
        except (TypeError, ValueError):
            return []
        violation = _ledger_says_violation(family, dsl_hit, facts)
        if violation is None or not violation:
            return []
        candidate = res.rule
        return [LedgerHit(
            family=family,
            rule_code=res.rule_code or "",
            namespace=res.namespace or "CN",
            official_no=res.official_no,
            subject_ref=subject_ref,
            quote=_rule_quote(candidate),
            source_ref=_rule_source(candidate),
            detail={
                "dsl": res.rule.dsl.to_dict(),
                "facts": {k: v for k, v in facts.items() if v is not None},
                "category": category,
                "official_no": res.official_no,
            },
        )]


def fee_line_facts(line: dict[str, Any], limit_price: Any = None) -> dict[str, Any]:
    """费用明细 → 台账 DSL 可求值的事实。

    变量名与 `rules.pipeline.FIELD_SOURCE` 一致：line.price / line.unit /
    line.spec / price.limit。
    """
    return {
        "line.price": line.get("price"),
        "line.unit": line.get("unit"),
        "line.spec": line.get("spec"),
        "price.limit": limit_price,
    }


@dataclass
class RuleBindingSummary:
    """台账接线摘要：判定层与台账的关系一眼看得见。"""

    resolved: dict[str, Any] = field(default_factory=dict)
    unpublished: list[str] = field(default_factory=list)
    ambiguous: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    unregistered_categories: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "resolved": dict(self.resolved),
            "unpublished": list(self.unpublished),
            "ambiguous": list(self.ambiguous),
            "conflicts": list(self.conflicts),
            "unregistered_categories": list(self.unregistered_categories),
            "bound": bool(self.resolved),
        }


def bind_clues(
    session: Session,
    clues: list[dict[str, Any]],
    *,
    day: date,
    facts_by_ref: dict[str, dict[str, Any]] | None = None,
    codes_by_ref: dict[str, Any] | None = None,
    regions: tuple[str, ...] = (),
    department: str | None = None,
) -> RuleBindingSummary:
    """把台账规则接到线索上（规则号、命名空间、台账号、DSL 结论）。

    · 解析到规则 → 线索的 `rule_code` 换成台账正式规则号，并记命名空间与台账号；
    · 解析不到 → 保留内置默认规则号，在摘要里登记"该族未发布/不唯一"；
    · 台账 DSL 与内置依据口径冲突 → 线索降为**未判定**（不给拒付结论），
      冲突进 `conflicts`，等规则维护岗裁决。
    """
    summary = RuleBindingSummary()
    cache: dict[tuple[str, str], Resolution] = {}
    for clue in clues:
        category = clue.get("category")
        check = RULE_CHECK_BY_CATEGORY.get(category or "")
        if not check:
            continue
        family = RULE_FAMILY_BY_CHECK.get(check)
        if family is None:
            # 类别登记了、族没登记 → 显式告警（此前 KeyError 直接崩掉整条判定）
            summary.unregistered_categories.append(
                f"线索类别 {category} 没有登记规则族，无法解析台账规则号")
            continue
        ref = str(clue.get("subject_ref") or "")
        key = (family, ref)
        res = cache.get(key)
        if res is None:
            res = resolve_for_check(
                session, day, family=family,
                codes=(codes_by_ref or {}).get(ref),
                regions=regions, department=department,
            )
            cache[key] = res
        if res.rule is None:
            clue["rule_binding"] = "台账未解析"
            clue["rule_binding_reason"] = res.reason
            if res.ambiguous:
                summary.ambiguous.append({
                    "family": family, "reason": res.reason,
                    "candidates": list(res.candidates),
                })
            elif family not in summary.unpublished:
                summary.unpublished.append(family)
            continue
        rule = res.rule
        clue["rule_code"] = res.rule_code
        clue["rule_namespace"] = res.namespace
        if res.official_no:
            clue["rule_official_no"] = res.official_no
        clue["rule_binding"] = "台账发布"
        # 依据文本必须与**所挂规则同源**（R12-S-2''）：
        # 双违反场景（内置 0.42 + 台账 0.30）此前只换规则号，
        # quote 还停在"目录支付标准 0.4200"，与 0.30 的台账条款不同源 ——
        # 文档里"依据是台账规则号与原条款文本"在此场景不实。
        # 现在把台账原文并进 quote（原文逐字保留），并单列到 detail。
        ledger_text = (rule.source_clause_text or "").strip()
        current_quote = (clue.get("quote") or "").strip()
        if ledger_text and ledger_text != current_quote:
            clue["quote"] = (
                f"{current_quote}；【台账 {rule.rule_code} 依据】{ledger_text}"
                if current_quote else ledger_text
            )
            clue["detail"] = {
                **(clue.get("detail") or {}),
                "ledger_clause_text": ledger_text,
                "ledger_rule_code": rule.rule_code,
            }
        summary.resolved[family] = {
            "rule_code": res.rule_code,
            "namespace": res.namespace,
            "official_no": res.official_no,
        }
        if rule.dsl is None or not facts_by_ref:
            continue
        facts = facts_by_ref.get(ref)
        if facts is None:
            continue
        try:
            dsl_hit = evaluate_dsl(rule.dsl, facts)
        except (TypeError, ValueError):
            continue
        clue["rule_dsl_hit"] = dsl_hit
        violation = _ledger_says_violation(family, dsl_hit, facts)
        if violation is None:
            # 台账无法判定（要素不可解析）→ 不下结论，也不制造冲突
            continue
        if not violation and clue.get("group") == GROUP_VIOLATION:
            reason = (f"台账规则 {rule.rule_code}（{rule.namespace}）的条件在本行不成立，"
                      "与内置依据口径不一致，需规则维护岗裁决")
            clue["undetermined_reason"] = clue.get("undetermined_reason") or reason
            clue["rule_conflict"] = True
            summary.conflicts.append({
                "family": family, "rule_code": rule.rule_code,
                "namespace": rule.namespace, "subject_ref": ref,
            })
    summary.unpublished.sort()
    return summary
