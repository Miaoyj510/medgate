"""限定支付范围要素比对（增量 1.6；第 5 轮评审修订版）。

对应 PRD FR-COST-02：目录备注里的限定条件（如「限用于 2 型糖尿病患者」）
要与病例诊断要素做比对，输出命中与未命中的具体条款要素。

这一版改在根上的几条：

  1. **要素是有身份的编码对象**（R4-B3）：要素来自 `scope_element` 词典
     （编码、父要素、别名、生效区间），条款侧与病例侧用同一套规则归一。
  2. **"没有数据"不等于"不符合"**（R4-B2）：病例侧解析不出任何已登记要素时，
     判 `unknown`（未判定），不出「支付范围不符」线索。
  3. **诊断映射的生效区间参与判定**（R4-B4）：同一 local_code 命中多行 →
     要素归属不唯一 → `unknown`。
  4. **父要素参与判定**（R5-B6）：条款写大类、病例写具体子型时，
     父条款被子要素满足；父子关系断裂或成环 → `unknown` + 治理待办。
  5. **关系词要认出来**（R4-B3② / R5-B6）：「且/合并/伴」是"且"→ 不判定；
     「或/或者」明确是"或"→ 继续判定；多要素但无枚举分隔 → 关系不明 → 不判定。

四态语义：

  not_restricted 目录条目没有限定支付范围        → 无条件，无线索
  matched        限定要素已覆盖且有交集          → 条件满足，无线索
  not_matched    两侧都已解析且无交集              → 「支付范围不符」线索
  unknown        任一侧无法解析                    → 未判定，不出结论
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from ..elements import (
    case_elements,
    contradicted_required,
    load_index,
    match_elements,
    negated_required,
)
from ..codes import RULE_SCOPE, SCOPE_VIOLATION

SCOPE_NOT_RESTRICTED = "not_restricted"
SCOPE_MATCHED = "matched"
SCOPE_NOT_MATCHED = "not_matched"
SCOPE_UNKNOWN = "unknown"

# 条款里出现这些连接词 → 要素之间是"且"关系，不能按"或"判定
_AND_MARKERS = ("且", "并", "同时", "合并", "伴", "不低于", "不高于", "以上", "以及")
# 条款里出现这些连接词 → 要素之间是"或"关系（可以判定）
_OR_MARKERS = ("或", "或者", "或是")
# 枚举分隔符：没有它又出现多个要素 → 关系不明
_ENUM_SEPARATORS = ("、", ",", "，", ";", "；", "/")


@dataclass(frozen=True)
class ScopeEvaluation:
    """限定支付范围比对结果。"""

    state: str
    restriction_text: str | None = None
    required: tuple[str, ...] = ()
    required_names: tuple[str, ...] = ()
    hit: tuple[str, ...] = ()
    missed: tuple[str, ...] = ()
    case_elements: tuple[str, ...] = ()
    reason: str | None = None
    relation: str | None = None
    clue: dict[str, Any] | None = None
    governance: tuple[dict[str, Any], ...] = ()

    @property
    def determined(self) -> bool:
        """是否已完成判定（未判定不算）。"""
        return self.state in (SCOPE_NOT_RESTRICTED, SCOPE_MATCHED, SCOPE_NOT_MATCHED)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "restriction_text": self.restriction_text,
            "required": list(self.required),
            "required_names": list(self.required_names),
            "hit": list(self.hit),
            "missed": list(self.missed),
            "case_elements": list(self.case_elements),
            "reason": self.reason,
            "relation": self.relation,
            "clue": self.clue,
            "governance": list(self.governance),
        }


def _relation_of(text: str, element_count: int) -> tuple[str | None, str | None]:
    """判断条款里要素之间的关系，返回 (relation, 不判定的原因)。"""
    has_and = any(marker in text for marker in _AND_MARKERS)
    has_or = any(marker in text for marker in _OR_MARKERS)
    if has_and and has_or:
        return "AND?", "限定条款同时含「且」与「或」，要素关系无法确定（未判定）"
    if has_and:
        return "AND?", "限定条款含「且/合并/伴」等连接词，要素关系不是「或」，不做判定（未判定）"
    if has_or:
        return "OR", None
    if element_count > 1 and not any(mark in text for mark in _ENUM_SEPARATORS):
        return "AND?", "限定条款出现多个要素但无明确枚举分隔，关系不明（未判定）"
    return "OR", None


def evaluate_scope(
    session: Session,
    *,
    restriction_text: str | None,
    diagnoses: list[dict[str, Any]],
    version_key,
    source_ref: str | None = None,
) -> ScopeEvaluation:
    """比对限定支付范围与病例诊断要素。

    `version_key` 提供就诊日期：要素词典、诊断映射都按它过滤（R4-B4）。
    """
    text = (restriction_text or "").strip()
    if not text:
        return ScopeEvaluation(state=SCOPE_NOT_RESTRICTED, restriction_text=None)

    day = version_key.service_date
    triple = version_key.version_triple

    index = load_index(session, day)
    required = match_elements(text, list(index.elements))
    if not required:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            reason="限定条款涉及的要素未登记进要素词典，无法判断是否满足（未判定，不出结论）",
        )

    relation, relation_reason = _relation_of(text, len(required))
    if relation == "AND?":
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            relation=relation,
            reason=relation_reason,
        )

    case = case_elements(session, diagnoses, day, index=index)
    if case.ambiguous:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            case_elements=tuple(sorted(case.codes)),
            reason="诊断映射命中多行，要素归属不唯一（未判定）",
        )
    required_codes = {el.code for el in required}

    # 矛盾记载 = 同一要素**既被确认又被明确否认**（R12-Z-3''）：
    # 「病史无糖尿病 + 现病史2型糖尿病」是模板残留或录入错误。
    # CR-1「不确定取更不出结论的一侧」：判未判定进人工。
    # 此前费用侧单边判"确定不符"（且零线索）、用药侧单边判"确定命中"——
    # 同一份病历两闸结论相反。
    contradicted = contradicted_required(index, case, required_codes)
    if contradicted:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(sorted(required_codes)),
            required_names=tuple(el.name for el in required),
            case_elements=tuple(sorted(case.codes)),
            relation=relation,
            reason=(
                "病例对要素 " + "、".join(contradicted)
                + " 同时存在确认与否定记载（矛盾），无法确定是否满足限定条件，"
                  "未判定（需人工确认）"
            ),
        )

    # 否定表述 = **确定没有**这个病（R11-Q-4'）：
    # 条款要求 E-DM-2TYPE、病例明确否认 E-DM-2TYPE → **确定不满足** →
    # 支付范围不符。此前落到下面的"要素缺失 → 未判定"分支，
    # 把"确定没有"说成"缺数据"，两处代码与注释三个口径。
    #
    # **必须带线索**（R12-Z-3''）：此前该分支只给 state=not_matched、
    # **零线索**，而 gate 侧把 NOT_MATCHED 计为 covered
    # → "确定不符"变成**静默放行**（最坏方向：拒付认定缺失）。
    denied = negated_required(index, case, required_codes)
    if denied:
        denied_names = [el.name for el in required if el.code in denied]
        clue = {
            "category": SCOPE_VIOLATION,
            "rule_code": RULE_SCOPE,
            # 依据原文 = **限定条款原文**；"病例否认了哪个要素"是病例事实，
            # 放进 detail 而不是 quote —— quote 只放依据原文（HB-4）。
            "quote": text,
            "source_ref": source_ref or "医保目录限定支付范围（备注列）",
            "version_triple": triple,
            "confidence": 0.85,
            "undetermined_reason": None,
            "detail": {
                "required_elements": sorted(required_codes),
                "required_names": [el.name for el in required],
                "missed_elements": sorted(denied),
                "missed_names": denied_names,
                "case_elements": sorted(case.codes),
                "diagnosis_mapping": list(case.details),
                "relation": relation,
                "negated": True,
                "negation_reason": (
                    "病例明确否认要素 " + "、".join(denied)
                    + "（确定没有该病）→ 限定条件确定不满足"
                ),
            },
        }
        return ScopeEvaluation(
            state=SCOPE_NOT_MATCHED,
            restriction_text=text,
            required=tuple(sorted(required_codes)),
            required_names=tuple(el.name for el in required),
            missed=tuple(denied),
            case_elements=tuple(sorted(case.codes)),
            relation=relation,
            reason=(
                "病例明确否认要素 " + "、".join(denied)
                + "（确定没有该病）→ 限定条件确定不满足"
            ),
            clue=clue,
        )

    if not case.resolvable:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            case_elements=(),
            reason="病例诊断要素缺失或无法解析到已登记要素，未判定（没有数据不等于不符合）",
        )

    # 疑似表述：「疑似2型糖尿病」——要素**成不成立不确定**。
    # CR-1「不确定取更不出结论的一侧」：判"不符"是出了结论，
    # 判"命中"同样是。所以判**未判定**，把不确定性留给人工（R10-B9）。
    #
    # 否定表述（「无2型糖尿病」「排除2型糖尿病」）是**确定没有**这个病，
    # 已在 case_elements 里被排除出 codes —— 于是走到下面的 hit/missed
    # 判定，得到"未命中 → 支付范围不符"，那是**确定结论**，方向正确。
    # 疑似表述只影响**与本条款相关**的要素（R11-Z-4）：
    # 病例里挂着「疑似房颤」，不该把「限用于 2 型糖尿病患者」的**确定命中**
    # 降级成未判定。此前 `case.uncertain` 是**案件级布尔** ——
    # 任何一条疑似诊断（与本条款无关）都会拖累整件，多诊断件几乎必然触发。
    relevant_suspected = sorted(
        set(case.suspected_codes) & {el.code for el in required}
    )
    if relevant_suspected:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            case_elements=tuple(sorted(case.codes)),
            reason=(
                "病例诊断存在疑似/待排表述（要素 "
                + "、".join(relevant_suspected)
                + "），其是否成立不确定，未判定（需人工确认）"
            ),
        )

    # 父子关系断裂 / 成环 → 祖先闭包不可信 → 未判定（R5-B6）
    broken = {g.get("code") for g in index.governance}
    if (required_codes | set(case.codes)) & broken:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(sorted(required_codes)),
            required_names=tuple(el.name for el in required),
            case_elements=tuple(sorted(case.codes)),
            relation=relation,
            reason="要素词典的父子关系不完整，无法确定要素是否被满足（未判定）",
            governance=index.governance,
        )

    # 病例比条款更粗：条款要求子要素，病例只登记了上位要素 → 粒度不足，
    # 判未判定（R6-Q4②）。把"写得太粗"说成"不符合"是误拒。
    coarser = [
        el for el in required
        if el.code not in case.direct_codes
        and set(index.ancestors(el.code)) & set(case.direct_codes)
    ]
    if coarser:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(sorted(required_codes)),
            required_names=tuple(el.name for el in required),
            case_elements=tuple(sorted(case.codes)),
            relation=relation,
            reason="病例诊断粒度不足以判断是否满足限定条件"
                   "（条款要求更细的要素，病例只登记了上位要素），未判定",
        )

    hit = required_codes & set(case.codes)
    missed = required_codes - set(case.codes)
    if hit:
        return ScopeEvaluation(
            state=SCOPE_MATCHED,
            restriction_text=text,
            required=tuple(sorted(required_codes)),
            required_names=tuple(el.name for el in required),
            hit=tuple(sorted(hit)),
            missed=tuple(sorted(missed)),
            case_elements=tuple(sorted(case.codes)),
            relation=relation,
        )

    clue = {
        "category": SCOPE_VIOLATION,
        "rule_code": RULE_SCOPE,
        "quote": text,
        "source_ref": source_ref or "医保目录限定支付范围（备注列）",
        "version_triple": triple,
        "confidence": 0.85,
        "undetermined_reason": None,
        "detail": {
            "required_elements": sorted(required_codes),
            "required_names": [el.name for el in required],
            "missed_elements": sorted(missed),
            "missed_names": [el.name for el in required if el.code in missed],
            "case_elements": sorted(case.codes),
            "diagnosis_mapping": list(case.details),
            "relation": relation,
        },
    }
    return ScopeEvaluation(
        state=SCOPE_NOT_MATCHED,
        restriction_text=text,
        required=tuple(sorted(required_codes)),
        required_names=tuple(el.name for el in required),
        hit=(),
        missed=tuple(sorted(missed)),
        case_elements=tuple(sorted(case.codes)),
        relation=relation,
        reason="限定条件要求的要素在病例诊断中均未出现",
        clue=clue,
    )
