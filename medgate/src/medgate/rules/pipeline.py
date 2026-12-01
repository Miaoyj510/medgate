"""两库规则批次 → 可判定规则的转换流水线（增量 1.13）。

对应 PRD 9.5 的 S3~S8、S10 与 6.4 FR-RULE-01~06。

本实现**只做确定性部分**：分类、边界检查、条件形式化、数据绑定、样例生成、
人工确认、发布灰度、影响面分析、命中分布与疑似误报清单。
凡是需要"人判断"的地方，一律产出**候选 + 必审标记**，不自动放行。

流水线各步与其产出：

  S3 语义分类   → 费用类 / 用药类 / 跨类（跨类必审）
  S4 边界检查   → 触碰「限定支付范围 vs 临床禁忌」边界的规则必审
  S5 条件形式化 → DSL（变量 / 算子 / 取值域），解析不出来即不可判定
  S6 数据绑定   → 绑定到目录字段 / 编码库 / 说明书字段 / DDI；失败项必审
  S7 样例生成   → 由 DSL 生成正例与反例
  S8 人工确认   → 保留批次号、原条款文本与转换人（FR-RULE-02）
  S10 发布灰度  → 按规则族 / 科室灰度，可回滚，切换留痕（FR-RULE-04）

**一个规则只能读一个知识库**（PRD 9.4 / LB-5）：同时引用费用侧字段与用药侧字段
的规则判为「跨类 + 边界项」，不得直接发布——
两个闸门各有独立知识库，跨库互推是本项目最常见也最容易被追问的错误。

DSL 形态：**若干条件的合取**（AND）。每个条件 = 变量 + 算子 + 取值域。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    CANDIDATE_BOUND,
    CANDIDATE_CLASSIFIED,
    CANDIDATE_CONFIRMED,
    CANDIDATE_DRAFT,
    CANDIDATE_REJECTED,
    CANDIDATE_RELEASED,
    CLASS_COST,
    CLASS_CROSS,
    CLASS_DRUG,
    CLASS_UNCLASSIFIED,
    SCOPE_GLOBAL,
    RuleCandidate,
    RuleRelease,
)

# ---- 变量 → 数据来源（S6 绑定表）----
FIELD_SOURCE: dict[str, str] = {
    "line.price": "fee_line.price ↔ price_standard.limit_price（费用侧）",
    "line.unit": "fee_line.unit（费用侧）",
    "line.spec": "fee_line.spec（费用侧）",
    "scope.elements": "scope_element.code（限定支付范围要素，费用侧）",
    "code.system": "code_mapping.system（编码库，费用侧）",
    "price.limit": "price_standard.limit_price（费用侧）",
    "label.allergen_keywords": "drug_label.allergen_keywords（说明书，用药侧）",
    "label.max_dose_per_day": "drug_label.max_dose_per_day（说明书，用药侧）",
    "label.boxed_warning": "drug_label.boxed_warning（说明书，用药侧）",
    "ddi.pair": "ddi_rule（药品对，用药侧）",
}

COST_SIDES = ("fee_line", "price_standard", "scope_element", "code_mapping")
DRUG_SIDES = ("drug_label", "ddi_rule", "说明书")

# 算子集合
OPERATORS = ("gt", "gte", "lt", "lte", "eq", "in", "not_in", "match_any", "exists")
LIST_OPERATORS = ("in", "not_in", "match_any")

# 边界词：条款文本同时出现两侧语义 → 边界项
_COST_WORDS = ("支付范围", "限价", "支付标准", "医保支付", "目录")
_DRUG_WORDS = ("禁忌", "禁用", "剂量", "相互作用", "适应症")


@dataclass(frozen=True)
class Condition:
    """DSL 的一个条件：变量 + 算子 + 取值域。"""

    variable: str
    op: str
    value: Any = None

    @property
    def side(self) -> str:
        source = FIELD_SOURCE.get(self.variable, "")
        if any(s in source for s in DRUG_SIDES):
            return "drug"
        if any(s in source for s in COST_SIDES):
            return "cost"
        return "unknown"

    def to_dict(self) -> dict[str, Any]:
        return {"variable": self.variable, "op": self.op, "value": self.value}


@dataclass(frozen=True)
class Dsl:
    """S5：条件形式化的结果（若干条件的合取）。"""

    conditions: tuple[Condition, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"conditions": [c.to_dict() for c in self.conditions]}

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "Dsl":
        return Dsl(conditions=tuple(
            Condition(variable=c["variable"], op=c["op"], value=c.get("value"))
            for c in (data.get("conditions") or [])
        ))

    @property
    def sides(self) -> set[str]:
        return {c.side for c in self.conditions}

    @property
    def side(self) -> str:
        """整体读的是哪一侧；两侧都读 = 跨类。"""
        sides = self.sides
        if "unknown" in sides or not sides:
            return "unknown"
        if sides == {"cost"}:
            return "cost"
        if sides == {"drug"}:
            return "drug"
        return "cross"


def _now() -> datetime:
    return datetime.now()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def parse_value(op: str, raw: str | None) -> Any:
    """把取值域字符串解析成 DSL 取值。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if op in LIST_OPERATORS:
        return [p.strip() for p in text.replace("，", ";").split(";") if p.strip()]
    if op in ("gt", "gte", "lt", "lte"):
        try:
            return float(text)
        except ValueError:
            return text
    if op == "exists":
        return text.lower() in ("1", "true", "是", "yes")
    return text


def _dsl_of(candidate: RuleCandidate) -> Dsl | None:
    if not candidate.dsl_json:
        return None
    try:
        return Dsl.from_dict(json.loads(candidate.dsl_json))
    except (json.JSONDecodeError, KeyError):
        return None


def formalize(
    candidate: RuleCandidate,
    *,
    variable: str,
    op: str,
    raw_value: str | None,
) -> Dsl | None:
    """S5：条件形式化。算子不认识 → 不可判定（返回 None，不猜）。

    变量 / 算子 / 取值域三列都支持「;」分隔的**多条件合取**；
    三列数量必须一致，对不上即不可判定。
    """
    variables = [v.strip() for v in str(variable or "").replace("，", ";").split(";") if v.strip()]
    operators = [o.strip() for o in str(op or "").replace("，", ";").split(";") if o.strip()]
    if not variables or not operators:
        return None
    if len(variables) != len(operators):
        return None
    # 取值域：单变量时整串是该变量的值（列表值内部的 ";" 交给 parse_value 拆）；
    # 多变量时按 ";" 对齐，多出来的部分归给最后一个条件（列表值不能被拆散）。
    parts = [v.strip() for v in str(raw_value or "").replace("，", ";").split(";")] if raw_value else []
    values: list[str | None] = []
    if len(variables) == 1:
        values = [raw_value]
    elif not parts:
        values = [None] * len(variables)
    elif len(parts) >= len(variables):
        values = parts[: len(variables) - 1] + [";".join(parts[len(variables) - 1:])]
    else:
        values = parts + [None] * (len(variables) - len(parts))
    conditions: list[Condition] = []
    for var, operator, raw in zip(variables, operators, values):
        if operator not in OPERATORS:
            return None
        conditions.append(Condition(variable=var, op=operator, value=parse_value(operator, raw)))
    dsl = Dsl(conditions=tuple(conditions))
    candidate.dsl_json = _dump(dsl.to_dict())
    return dsl


def classify(candidate: RuleCandidate) -> str:
    """S3：语义分类（费用类 / 用药类 / 跨类）。"""
    dsl = _dsl_of(candidate)
    if dsl is None:
        return CLASS_UNCLASSIFIED
    side = dsl.side
    if side in ("cost", "drug", "cross"):
        return {"cost": CLASS_COST, "drug": CLASS_DRUG, "cross": CLASS_CROSS}[side]
    return CLASS_UNCLASSIFIED


def check_boundary(candidate: RuleCandidate, classification: str | None = None) -> bool:
    """S4：是否触碰「限定支付范围 vs 临床禁忌」边界。

    两条判据都算边界项：
      ① 规则同时引用费用侧与用药侧字段（一个规则跨两个知识库，违反 LB-5）；
      ② 原条款文本同时出现两侧语义词。
    """
    classification = classification or classify(candidate)
    if classification == CLASS_CROSS:
        return True
    text = candidate.source_clause_text or ""
    has_cost = any(w in text for w in _COST_WORDS)
    has_drug = any(w in text for w in _DRUG_WORDS)
    return has_cost and has_drug


def bind(candidate: RuleCandidate) -> dict[str, Any]:
    """S6：数据绑定。绑定不到 → 绑定失败项必审。"""
    dsl = _dsl_of(candidate)
    if dsl is None:
        candidate.binding_json = _dump({"bound": False, "reason": "DSL 不可判定"})
        candidate.binding_ok = False
        return {"bound": False, "reason": "DSL 不可判定", "source": None}
    sources = []
    for condition in dsl.conditions:
        source = FIELD_SOURCE.get(condition.variable)
        if not source:
            candidate.binding_json = _dump(
                {"bound": False, "reason": f"未知变量 {condition.variable}"})
            candidate.binding_ok = False
            return {"bound": False, "reason": f"未知变量 {condition.variable}", "source": None}
        sources.append({"variable": condition.variable, "source": source,
                        "side": condition.side, "op": condition.op})
    binding = {"bound": True, "sources": sources, "side": dsl.side}
    candidate.binding_json = _dump(binding)
    candidate.binding_ok = True
    return binding


def classify_and_bind(candidate: RuleCandidate) -> dict[str, Any]:
    """跑 S3~S6，返回这一步的结果摘要。"""
    classification = classify(candidate)
    boundary = check_boundary(candidate, classification)
    candidate.classification = classification
    candidate.boundary_flag = boundary
    binding = bind(candidate)
    if candidate.status == CANDIDATE_DRAFT:
        candidate.status = CANDIDATE_CLASSIFIED
    if binding["bound"] and candidate.status == CANDIDATE_CLASSIFIED:
        candidate.status = CANDIDATE_BOUND
    return {
        "classification": classification,
        "boundary_flag": boundary,
        "binding": binding,
        "needs_human": classification in (CLASS_CROSS, CLASS_UNCLASSIFIED)
                       or boundary
                       or not binding["bound"],
        "status": candidate.status,
    }


def evaluate_dsl(dsl: Dsl, facts: dict[str, Any]) -> bool:
    """求值 DSL（条件合取；用于样例生成与影子运行的事实比对）。"""
    if not dsl.conditions:
        return False
    return all(_eval_condition(condition, facts) for condition in dsl.conditions)


def _eval_condition(condition: Condition, facts: dict[str, Any]) -> bool:
    actual = facts.get(condition.variable)
    value = condition.value
    if condition.op == "exists":
        return bool(actual)
    if actual is None:
        return False
    if condition.op == "gt":
        return float(actual) > float(value)
    if condition.op == "gte":
        return float(actual) >= float(value)
    if condition.op == "lt":
        return float(actual) < float(value)
    if condition.op == "lte":
        return float(actual) <= float(value)
    if condition.op == "eq":
        return str(actual) == str(value)
    if condition.op == "in":
        wanted = [str(v) for v in (value or [])]
        if isinstance(actual, (list, tuple, set)):
            return any(str(item) in wanted for item in actual)
        return str(actual) in wanted
    if condition.op == "not_in":
        wanted = [str(v) for v in (value or [])]
        if isinstance(actual, (list, tuple, set)):
            return not any(str(item) in wanted for item in actual)
        return str(actual) not in wanted
    if condition.op == "match_any":
        return any(str(v) in str(actual) for v in (value or []))
    return False


def generate_samples(candidate: RuleCandidate) -> list[dict[str, Any]]:
    """S7：样例生成（正例 + 反例）。

    样例是**结构化事实**，不是自然语言病例：规则的判定只看事实，
    事实里有什么就比什么，不多不少。
    """
    dsl = _dsl_of(candidate)
    if dsl is None:
        return []
    positive = _facts_for(dsl, hit=True)
    negative = _facts_for(dsl, hit=False)
    samples: list[dict[str, Any]] = []
    if positive:
        samples.append({
            "rule_code": candidate.rule_code,
            "label": "正例",
            "expected": True,
            "facts": positive,
        })
    if negative:
        samples.append({
            "rule_code": candidate.rule_code,
            "label": "反例",
            "expected": False,
            "facts": negative,
        })
    return samples


def _facts_for(dsl: Dsl, *, hit: bool) -> dict[str, Any] | None:
    facts: dict[str, Any] = {}
    for condition in dsl.conditions:
        value = condition.value
        if condition.op == "exists":
            facts[condition.variable] = True if hit else False
        elif condition.op in LIST_OPERATORS:
            if not value:
                return None
            if hit:
                facts[condition.variable] = list(value)[:1]
            else:
                facts[condition.variable] = ["__不存在的要素__"]
        elif condition.op in ("gt", "gte", "lt", "lte"):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            if hit:
                facts[condition.variable] = number + 1 if condition.op in ("gt", "gte") else number - 1
            else:
                facts[condition.variable] = number - 1 if condition.op in ("gt", "gte") else number + 1
        else:
            facts[condition.variable] = value if hit else "__不匹配__"
    return facts or None


def confirm(
    session: Session,
    candidate: RuleCandidate,
    *,
    reviewer: str,
    note: str | None = None,
) -> dict[str, Any]:
    """S8：人工确认（FR-RULE-02）。

    跨类 / 边界项 / 绑定失败项**必审**，其余也要有确认人；确认后保留
    批次号、原条款文本与转换人，不得丢失出处。
    """
    if not reviewer:
        return {"ok": False, "reason": "必须记录确认人（FR-RULE-02）"}
    if candidate.status == CANDIDATE_CONFIRMED:
        return {"ok": False, "reason": "该候选规则已确认，确认记录不可修改"}
    if not candidate.source_clause_text:
        return {"ok": False, "reason": "缺少原条款文本，不得确认（FR-RULE-02）"}
    candidate.confirmed_by = reviewer
    candidate.confirmed_at = _now()
    candidate.review_note = note
    candidate.status = CANDIDATE_CONFIRMED
    session.flush()
    return {"ok": True, "status": candidate.status, "confirmed_by": reviewer}


def reject(
    session: Session,
    candidate: RuleCandidate,
    *,
    reviewer: str,
    note: str,
) -> dict[str, Any]:
    """S8：人工退回（不进入生产规则集）。"""
    if not reviewer or not note:
        return {"ok": False, "reason": "退回必须记录复核人与理由"}
    candidate.confirmed_by = reviewer
    candidate.confirmed_at = _now()
    candidate.review_note = note
    candidate.status = CANDIDATE_REJECTED
    session.flush()
    return {"ok": True, "status": candidate.status}


def release(
    session: Session,
    candidate: RuleCandidate,
    *,
    scope_type: str = SCOPE_GLOBAL,
    scope_value: str | None = None,
    effective_from: date | None = None,
    released_by: str | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    """S10：发布与灰度（FR-RULE-04）。未确认的候选不得发布。"""
    if candidate.status != CANDIDATE_CONFIRMED:
        return {"ok": False, "reason": f"候选规则状态为 {candidate.status}，未确认不得发布"}
    if candidate.boundary_flag:
        return {"ok": False, "reason": "边界项/跨类规则不得直接发布，须先拆分到单闸门"}
    if not candidate.binding_ok:
        return {"ok": False, "reason": "数据绑定失败，不得发布"}
    release_row = RuleRelease(
        rule_code=candidate.rule_code,
        version=version or f"{candidate.batch_no}-r1",
        scope_type=scope_type,
        scope_value=scope_value,
        effective_from=effective_from or date.today(),
        released_by=released_by or candidate.confirmed_by,
        released_at=_now(),
    )
    session.add(release_row)
    candidate.status = CANDIDATE_RELEASED
    session.flush()
    return {"ok": True, "release_id": release_row.id, "status": candidate.status}


def rollback(
    session: Session,
    release_row: RuleRelease,
    *,
    reason: str,
) -> dict[str, Any]:
    """S10：回滚（切换记录写留痕，FR-RULE-04）。"""
    if release_row.rolled_back_at is not None:
        return {"ok": False, "reason": "该发布已回滚"}
    if not reason:
        return {"ok": False, "reason": "回滚必须写明原因"}
    release_row.rolled_back_at = _now()
    release_row.rollback_reason = reason
    session.flush()
    return {"ok": True, "rolled_back_at": release_row.rolled_back_at.isoformat()}


def active_releases(session: Session, day: date | None = None) -> list[RuleRelease]:
    """当前生效的规则发布（未回滚、在生效期内）。"""
    day = day or date.today()
    rows = session.scalars(select(RuleRelease).order_by(RuleRelease.id)).all()
    return [
        row for row in rows
        if row.rolled_back_at is None
        and row.effective_from <= day
        and (row.effective_to is None or row.effective_to >= day)
    ]


def production_rules(session: Session, day: date | None = None) -> dict[str, dict[str, Any]]:
    """生产规则集：已确认已发布且当前生效的规则。"""
    out: dict[str, dict[str, Any]] = {}
    for rel in active_releases(session, day):
        candidate = session.scalars(
            select(RuleCandidate).where(RuleCandidate.rule_code == rel.rule_code)
        ).first()
        out[rel.rule_code] = {
            "release": rel,
            "candidate": candidate,
            "classification": candidate.classification if candidate else None,
            "namespace": candidate.namespace if candidate else None,
            "priority": candidate.priority if candidate else 10,
            "region_code": candidate.region_code if candidate else None,
        }
    return out


def detect_local_conflicts(session: Session) -> list[dict[str, Any]]:
    """FR-RULE-05：地方增补规则与国家规则的冲突**显式提示并留痕**，不静默覆盖。

    命名空间形如 `LOCAL-{统筹区}-{年份}-{序号}`；属地优先，但冲突要看得见。
    """
    conflicts: list[dict[str, Any]] = []
    candidates = session.scalars(select(RuleCandidate)).all()
    local = [c for c in candidates if (c.namespace or "").startswith("LOCAL-")]
    national = [c for c in candidates if not (c.namespace or "").startswith("LOCAL-")]
    for loc in local:
        for nat in national:
            same_family = bool(loc.rule_family) and loc.rule_family == nat.rule_family
            same_code = loc.rule_code == nat.rule_code
            if not (same_family or same_code):
                continue
            if (loc.priority or 10) >= (nat.priority or 10):
                continue      # 优先级不高于国家规则 → 不构成覆盖冲突
            conflicts.append({
                "type": "地方增补覆盖国家规则",
                "local_rule": loc.rule_code,
                "local_namespace": loc.namespace,
                "national_rule": nat.rule_code,
                "rule_family": loc.rule_family,
                "local_priority": loc.priority,
                "national_priority": nat.priority,
                "resolution": "按属地优先取地方规则，但必须显式提示并留痕",
            })
    return conflicts
