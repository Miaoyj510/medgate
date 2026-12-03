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

from ..codes import (
    ROLE_CLINICAL_PHARMACIST,
    ROLE_COST_REVIEWER,
    ROLE_RULE_MAINTAINER,
)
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
    SCOPE_DEPARTMENT,
    SCOPE_FAMILY,
    SCOPE_GLOBAL,
    RuleCandidate,
    RuleConfirmation,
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


def parse_conditions(
    *,
    variable: str,
    op: str,
    raw_value: str | None,
) -> tuple[Dsl | None, str]:
    """S5：把「变量 / 算子 / 取值域」解析成条件合取，返回 (DSL | None, 不可判定原因)。

    取值域对齐规则（R8-B5）：

      · **单变量**：整串就是该变量的取值，列表算子内部的 ";" 由 `parse_value` 拆；
      · **多变量**：取值段的数量必须与变量数量**一致**。
        数量不齐时此前把余段并入最后一个条件，结果给标量算子 `eq`
        塞进 "粒;盒" 这种多值串——**静默造出一条永远不可能成立的规则**。
        现在直接判不可判定，交人工改写（S5 的可判定率因此才是真数）。
    """
    variables = [v.strip() for v in str(variable or "").replace("，", ";").split(";") if v.strip()]
    operators = [o.strip() for o in str(op or "").replace("，", ";").split(";") if o.strip()]
    if not variables or not operators:
        return None, "缺少变量或算子"
    if len(variables) != len(operators):
        return None, f"变量数 {len(variables)} 与算子数 {len(operators)} 不一致"
    if raw_value is None or str(raw_value).strip() == "":
        values: list[str | None] = [None] * len(variables)
    elif len(variables) == 1:
        values = [str(raw_value)]
    else:
        parts = [v.strip() for v in str(raw_value).replace("，", ";").split(";")]
        if len(parts) != len(variables):
            return None, (
                f"多条件规则的取值段数 {len(parts)} 与变量数 {len(variables)} 不一致，"
                "无法确定哪段属于哪个条件"
            )
        values = parts
    conditions: list[Condition] = []
    for var, operator, raw in zip(variables, operators, values):
        if operator not in OPERATORS:
            return None, f"算子「{operator}」不在受控算子集内"
        parsed = parse_value(operator, raw)
        if operator not in LIST_OPERATORS and isinstance(parsed, str) and ";" in parsed:
            return None, (
                f"标量算子「{operator}」拿到多值串「{parsed}」，"
                "该规则不会被触发，需人工改写"
            )
        conditions.append(Condition(variable=var, op=operator, value=parsed))
    return Dsl(conditions=tuple(conditions)), ""


def formalize(
    candidate: RuleCandidate,
    *,
    variable: str,
    op: str,
    raw_value: str | None,
) -> Dsl | None:
    """S5 的写库入口：解析成功即把 DSL 落到候选规则上，失败返回 None。"""
    dsl, _reason = parse_conditions(variable=variable, op=op, raw_value=raw_value)
    if dsl is None:
        candidate.dsl_json = None
        return None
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
    # 列默认值要 INSERT 之后才生效，新建对象读到的 status 是 None，
    # 所以"未分类"要按 `not status or draft` 判（同一坑在签核轮也踩过一次）
    is_fresh = not candidate.status or candidate.status == CANDIDATE_DRAFT
    if is_fresh:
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
    positive = _facts_for(dsl, mode="positive")
    negative = _facts_for(dsl, mode="negative")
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


def _facts_for(dsl: Dsl, *, mode: str) -> dict[str, Any] | None:
    """按算子语义造事实。`mode` ∈ {"positive", "negative", "boundary"}。

    R8-B5 修的三件事：

      1. **方向**：`not_in` 的"规则触发"是值**不在**列表里，
         此前正例给了列表内的值 → 正例求值 False、反例 True，样例本身是反的；
      2. **边界**：`gt` 与 `gte` 此前共用同一对样例（差 ±1），
         两者都能通过，等于没测边界。现在正例取"刚好越界一点点"，
         另出一条 `boundary` 样例落在阈值本身上（gt 不应触发、gte 应触发）；
      3. **取值域合法**：金额类字段不能造出负数单价，
         此前 `number - 1` 在限价 0.35 时造出 -0.65 这种不可能的价格。
    """
    facts: dict[str, Any] = {}
    for condition in dsl.conditions:
        value = condition.value
        op = condition.op
        if op == "exists":
            facts[condition.variable] = mode == "positive"
        elif op in ("in", "match_any"):
            if not value:
                return None
            facts[condition.variable] = (
                list(value)[:1] if mode == "positive" else ["__不在词典内的要素__"]
            )
        elif op == "not_in":
            if not value:
                return None
            # 方向与 in 相反：不在列表里才算命中
            facts[condition.variable] = (
                ["__不在词典内的要素__"] if mode == "positive" else list(value)[:1]
            )
        elif op in ("gt", "gte", "lt", "lte"):
            try:
                number = float(value)
            except (TypeError, ValueError):
                return None
            if mode == "boundary":
                facts[condition.variable] = number
                continue
            # 阈值右侧一点点 = 触发；左侧一点点 = 不触发。金额不为负。
            step = max(abs(number) * 0.01, 0.01)
            above = number + step
            below = max(number - step, 0.0)
            upper_hits = op in ("gt", "gte")
            facts[condition.variable] = (
                above if (mode == "positive") == upper_hits else below
            )
        else:
            facts[condition.variable] = value if mode == "positive" else "__不匹配__"
    return facts or None


def selfcheck_samples(candidate: RuleCandidate) -> list[dict[str, Any]]:
    """S7 抽检：正例必须触发、反例必须不触发、边界样例按算子语义判定。

    返回不一致的样例清单（空 = 该规则的形式化与语义自洽）。
    这一步是**可判定率的实测证据**，不是装饰：样例造错时它会叫。
    """
    dsl = _dsl_of(candidate)
    if dsl is None:
        return [{
            "rule_code": candidate.rule_code,
            "issue": "规则不可形式化，无法生成样例",
        }]
    problems: list[dict[str, Any]] = []
    for mode, expected_by_op in (
        ("positive", True),
        ("negative", False),
        ("boundary", None),
    ):
        facts = _facts_for(dsl, mode=mode)
        if facts is None:
            problems.append({
                "rule_code": candidate.rule_code,
                "issue": f"{mode} 样例无法构造（取值域不合法或为空）",
            })
            continue
        actual = evaluate_dsl(dsl, facts)
        if mode == "boundary":
            # 边界样例只在**单条件**规则上有确定语义
            if len(dsl.conditions) != 1:
                continue
            op = dsl.conditions[0].op
            # 阈值本身上是否触发：gte/lte/eq/in/match_any 触发；
            # gt/lt/not_in 不触发（R8-B5）
            expected = op in ("gte", "lte", "eq", "in", "match_any")
            if expected is not actual:
                problems.append({
                    "rule_code": candidate.rule_code,
                    "issue": f"边界样例与算子 {op} 的语义不符（期望 {expected}，实际 {actual}）",
                })
            continue
        if actual != expected_by_op:
            problems.append({
                "rule_code": candidate.rule_code,
                "issue": f"{mode} 样例求值为 {actual}，期望 {expected_by_op}（facts={facts}）",
            })
    return problems


# 分类 → 必须确认的角色集合（PRD 9.5 S8：药师（用药类）+ 医保办（费用类）+ 规则维护岗）
REQUIRED_CONFIRMERS: dict[str, tuple[str, ...]] = {
    CLASS_COST: (ROLE_COST_REVIEWER, ROLE_RULE_MAINTAINER),
    CLASS_DRUG: (ROLE_CLINICAL_PHARMACIST, ROLE_RULE_MAINTAINER),
    CLASS_CROSS: (ROLE_COST_REVIEWER, ROLE_CLINICAL_PHARMACIST, ROLE_RULE_MAINTAINER),
    CLASS_UNCLASSIFIED: (ROLE_COST_REVIEWER, ROLE_CLINICAL_PHARMACIST, ROLE_RULE_MAINTAINER),
}


def confirmations_for(session: Session, candidate: RuleCandidate) -> list[RuleConfirmation]:
    return list(session.scalars(
        select(RuleConfirmation).where(RuleConfirmation.candidate_id == candidate.id)
        .order_by(RuleConfirmation.id)
    ).all())


def required_confirmer_roles(candidate: RuleCandidate) -> tuple[str, ...]:
    return REQUIRED_CONFIRMERS.get(candidate.classification, REQUIRED_CONFIRMERS[CLASS_UNCLASSIFIED])


def confirm(
    session: Session,
    candidate: RuleCandidate,
    *,
    reviewer: str,
    role: str,
    note: str | None = None,
    conclusion: str = "agree",
) -> dict[str, Any]:
    """S8：人工确认（FR-RULE-02 / R8-B6）。

    **一条候选规则要按分类集齐所有必需角色的确认才算通过**：
    费用类要医保办 + 规则维护岗，用药类要药师 + 规则维护岗，
    跨类与未分类要三方。此前只有一个 `confirmed_by` 字段，
    一个确认动作就把"三方全量必审"变成了"一个人说了算"。

    每次确认都是一条独立记录（追加写），保留角色、确认人、结论与意见。
    """
    if not reviewer or not role:
        return {"ok": False, "reason": "确认人与确认角色都不得为空（FR-RULE-02）"}
    if conclusion not in ("agree", "reject"):
        return {"ok": False, "reason": "确认结论只能是 agree 或 reject"}
    if not candidate.source_clause_text:
        return {"ok": False, "reason": "缺少原条款文本，不得确认（FR-RULE-02）"}
    required = required_confirmer_roles(candidate)
    if role not in required:
        return {"ok": False,
                "reason": f"该分类（{candidate.classification}）的确认角色为 "
                          f"{'/'.join(required)}，「{role}」不在其中",
                "hard_block": "ROLE"}
    already = confirmations_for(session, candidate)
    if any(row.role == role for row in already):
        return {"ok": False, "reason": f"角色「{role}」已确认过，确认记录只追加不可改"}

    session.add(RuleConfirmation(
        candidate_id=candidate.id, role=role, confirmer=reviewer,
        conclusion=conclusion, note=note, created_at=_now(),
    ))
    if conclusion == "reject":
        candidate.status = CANDIDATE_REJECTED
        candidate.confirmed_by = reviewer
        candidate.confirmed_at = _now()
        candidate.review_note = note
        session.flush()
        return {"ok": True, "status": candidate.status, "pending_roles": [],
                "reason": "该角色退回，候选规则不进入生产规则集"}

    agreed = {row.role for row in already if row.conclusion == "agree"} | {role}
    pending = [r for r in required if r not in agreed]
    candidate.review_note = note or candidate.review_note
    if not pending:
        candidate.status = CANDIDATE_CONFIRMED
        candidate.confirmed_by = " + ".join(sorted(agreed))
        candidate.confirmed_at = _now()
    session.flush()
    return {"ok": True, "status": candidate.status, "pending_roles": pending,
            "confirmed_by_roles": sorted(agreed), "reason": ""}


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
    if candidate.dsl_json:
        # 坏 DSL 不得发布（R12-S-6'）：此前 `dsl_json='{broken'` 照样 release 成功，
        # 求值时异常被吞成 []/continue —— 台账"显示已核验"却**从不参与判定**，
        # 且零痕迹。防线此前只在导入侧（新候选 binding_ok=False），
        # 已确认的候选被手改 DSL 就能绕过。
        try:
            Dsl.from_dict(json.loads(candidate.dsl_json))
        except (ValueError, TypeError, KeyError) as exc:
            return {"ok": False, "reason": (
                f"候选规则的 DSL 无法解析（{exc}），不得发布："
                "台账无法核验却显示已核验")}
    release_row = RuleRelease(
        rule_code=candidate.rule_code,
        namespace=candidate.namespace or "CN",
        version=version or f"{candidate.batch_no}-r1",
        scope_type=scope_type,
        scope_value=scope_value,
        # 生效日默认取**候选规则自身的生效日**，而不是"今天"：
        # 否则历史案件按就诊日回放时取不到当时的发布集（R10-B1）。
        effective_from=effective_from or candidate.effective_from or date.today(),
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


def find_candidate(
    session: Session,
    rule_code: str,
    namespace: str | None = None,
) -> RuleCandidate | None:
    """按 (规则号, 命名空间) 定位候选规则。同命名空间多候选 → 返回 None。

    刻意**不返回第一条**：同码多候选本身就是歧义，交人工裁决（R8-B6）。
    """
    stmt = select(RuleCandidate).where(RuleCandidate.rule_code == rule_code)
    if namespace and namespace != "CN":
        stmt = stmt.where(RuleCandidate.namespace == namespace)
    elif namespace == "CN":
        stmt = stmt.where(_national_namespace_clause())
    rows = list(session.scalars(stmt.order_by(RuleCandidate.id)).all())
    if len(rows) != 1:
        return None
    return rows[0]


def _signer_roles(session: Session, actor: str | None) -> list[str]:
    """某人在**签核资格表**里登记的角色（与 orchestration.signoff 同源）。

    这里本地实现一份是为避免 `rules` 包反向依赖 `orchestration`（循环导入）。
    """
    from ..models import SignerRegistry
    from sqlalchemy import select

    if not actor:
        return []
    return [row.role for row in session.scalars(
        select(SignerRegistry).where(SignerRegistry.actor == actor)
    ).all()]


def release_rule(
    session: Session,
    *,
    rule_code: str,
    namespace: str | None = None,
    scope_type: str = SCOPE_GLOBAL,
    scope_value: str | None = None,
    effective_from: date | None = None,
    released_by: str | None = None,
    version: str | None = None,
    actor_roles: list[str] | None = None,
) -> dict[str, Any]:
    """发布一条候选规则（R10-B1：此前 `release()` 全库无调用点）。

    这是给 API / CLI 用的**服务层入口**：定位候选 → 校验 → 发布 → 留痕。

    `actor_roles` 传入时做**发布权校验**（R11-Q-2'）：此前角色校验只在 API 层，
    CLI 完全不管 —— 同一操作两边要求不同。调用方把调用者在资格表里的角色传进来，
    规则维护岗之外的角色一律拒绝。
    """
    from ..codes import ROLE_RULE_MAINTAINER

    if actor_roles is None:
        # **库层自查**（R12-S-4''）：此前 `actor_roles=None`（默认值）即**跳过**校验 ——
        # 库层防线依赖调用者自觉，与 Q-2' 裁决"发布权按资格表判定"不符。
        # 现在没传角色时，用发布人自己去资格表查；查不到即拒绝。
        actor_roles = _signer_roles(session, released_by)
    if ROLE_RULE_MAINTAINER not in actor_roles:
        return {"ok": False, "reason": (
            f"发布规则需要「{ROLE_RULE_MAINTAINER}」角色，"
            f"当前角色为 {'/'.join(actor_roles) or '（无）'}"
            + (f"（发布人 {released_by!r} 未在资格表登记）"
               if not actor_roles and released_by else ""))}
    candidate = find_candidate(session, rule_code, namespace)
    if candidate is None:
        return {"ok": False, "reason": (
            f"规则号 {rule_code}"
            + (f"（命名空间 {namespace}）" if namespace else "")
            + "未唯一匹配到候选规则（同码多候选即为歧义，不得取第一条）")}
    result = release(
        session, candidate,
        scope_type=scope_type, scope_value=scope_value,
        effective_from=effective_from, released_by=released_by, version=version,
    )
    if result.get("ok"):
        result["rule_code"] = candidate.rule_code
        result["namespace"] = candidate.namespace or "CN"
        result["effective_from"] = (
            effective_from or candidate.effective_from or date.today()
        ).isoformat()
        _ensure_registry(session, candidate)
    return result


def _ensure_registry(session: Session, candidate: RuleCandidate) -> None:
    """发布时把规则号登记进注册表（R11-S-3'）。

    注册表是 code → 台账号的时点映射；台账里没有登记的规则号，
    影子运行会判成"已登记但没有生效发布"，命中分布直接失真。
    """
    from .registry import ensure_registered

    ensure_registered(session, candidate.rule_code,
                       official_no=candidate.rule_code,
                       source="规则台账自动登记")


def rollback_release(session: Session, *, release_id: int, reason: str) -> dict[str, Any]:
    """回滚一条发布（R10-B1：此前 `rollback()` 全库无调用点）。"""
    row = session.get(RuleRelease, release_id)
    if row is None:
        return {"ok": False, "reason": f"发布记录 {release_id} 不存在"}
    result = rollback(session, row, reason=reason)
    if result.get("ok"):
        result["release_id"] = release_id
        result["rule_code"] = row.rule_code
    return result


def active_releases(session: Session, day: date | None = None) -> list[RuleRelease]:
    """在 `day` 当日生效的规则发布（FR-GATE-04：重建**当时**的规则版本）。

    R12-S-4'：此前一律按"现在"过滤 `rolled_back_at is None` ——
    回滚一条规则会把**更早生效期**的发布从历史重建里一并抹掉，
    于是「按就诊日回放当时生效的规则」在回滚场景下不成立。
    现在：**回滚只对回滚之后的日子生效** —— 在回滚日之前的历史重建里，
    这条发布当时确实生效过，应当算数。
    """
    day = day or date.today()
    rows = session.scalars(select(RuleRelease).order_by(RuleRelease.id)).all()
    out: list[RuleRelease] = []
    for row in rows:
        if row.effective_from > day:
            continue
        if row.effective_to is not None and row.effective_to < day:
            continue
        if row.rolled_back_at is not None and row.rolled_back_at.date() <= day:
            # 回滚发生在 `day` 当日或更早 → 这条发布在该日已不生效
            continue
        out.append(row)
    return out


def _national_namespace_clause():
    """国家规则的命名空间：`CN` 或未填写。"""
    from sqlalchemy import or_

    return or_(RuleCandidate.namespace == "CN", RuleCandidate.namespace.is_(None))


def scope_applies(
    scope_type: str,
    scope_value: str | None,
    rule_family: str | None,
    department: str | None = None,
) -> bool:
    """灰度范围是否覆盖当前案件（R10-B1）。

    `global` 全量；`family` 只对该规则族生效；`dept` 只对指定科室生效。
    科室灰度**必须**能确认案件科室才套用 —— 科室不明时不得套用。
    """
    if scope_type == SCOPE_GLOBAL:
        return True
    if scope_type == SCOPE_FAMILY:
        return bool(scope_value) and rule_family == scope_value
    if scope_type == SCOPE_DEPARTMENT:
        return bool(department) and bool(scope_value) and scope_value == department
    return False


def production_rules(
    session: Session,
    day: date | None = None,
    *,
    department: str | None = None,
) -> dict[str, dict[str, Any]]:
    """生产规则集：已确认已发布且当前生效的规则（R8-B6 修订）。

    键是 **`(规则号, 命名空间)`** 而不是规则号：同一条规则号可以同时存在
    国家条目与地方增补条目，用规则号当字典键会让后写入的**静默覆盖**先发布的。
    另外候选表里同码多行时不再 `.first()` 取一条——**歧义即排除并报告**。
    """
    out: dict[str, dict[str, Any]] = {}
    ambiguous: list[str] = []
    for rel in active_releases(session, day):
        namespace = rel.namespace or "CN"
        # 灰度范围过滤（R10-B1）：`scope_type` / `scope_value` 此前只写不读，
        # "灰度发布"名不副实 —— 科室灰度的规则会套用到别的科室。
        # 精确按 (规则号, 命名空间) 定位候选：同码的国家条目与地方增补
        # 是两条合法规则，必须并存；只有**同一命名空间内**多候选才是歧义。
        candidates = session.scalars(
            select(RuleCandidate).where(
                RuleCandidate.rule_code == rel.rule_code,
                (RuleCandidate.namespace == namespace)
                if namespace != "CN"
                else _national_namespace_clause(),
            ).order_by(RuleCandidate.id)
        ).all()
        if len(candidates) > 1:
            ambiguous.append(
                f"{rel.rule_code}::{namespace}（{len(candidates)} 条候选：批次 "
                + "/".join(sorted({c.batch_no for c in candidates})) + "）"
            )
            continue
        candidate = candidates[0] if candidates else None
        if candidate is None:
            ambiguous.append(f"{rel.rule_code}::{namespace}（发布记录找不到对应候选规则）")
            continue
        if not scope_applies(rel.scope_type or SCOPE_GLOBAL, rel.scope_value,
                             candidate.rule_family, department):
            continue
        key = f"{rel.rule_code}::{namespace}"
        if key in out:
            ambiguous.append(f"{key}（同码同命名空间重复发布）")
            continue
        out[key] = {
            "release": rel,
            "candidate": candidate,
            "rule_code": rel.rule_code,
            "namespace": candidate.namespace,
            "classification": candidate.classification,
            "priority": candidate.priority,
            "region_code": candidate.region_code,
            "confirmer_roles": [row.role for row in confirmations_for(session, candidate)
                               if row.conclusion == "agree"],
        }
    if ambiguous:
        out["__ambiguous__"] = {"entries": ambiguous,
                                "reason": "同码多义，未纳入生产规则集（不得取第一条）"}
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
            # 属地优先是**无条件**的覆盖关系：命名空间是 LOCAL- 开头就覆盖同族国家规则。
            # 此前要求 `loc.priority < nat.priority` 才算冲突 ——
            # 等于把"属地优先"实现成"地方必须自己声明更高优先级才生效"，
            # PRD FR-RULE-05 被实现成了可选项（R10-S6）。
            # `priority` 只用于**同属地内**排序，不参与覆盖判定。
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
