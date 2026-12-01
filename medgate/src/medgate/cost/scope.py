"""限定支付范围要素比对（增量 1.6；第 4 轮评审修订版）。

对应 PRD FR-COST-02：目录备注里的限定条件（如「限用于 2 型糖尿病患者」）
要与病例诊断要素做比对，输出命中与未命中的具体条款要素。

第 4 轮评审指出的三个方向性问题，这一版改在根上：

  1. **要素是有身份的编码对象，不再是文本**（R4-B3）：要素来自 `scope_element`
     词典（有编码、父要素、别名、生效区间），条款侧按"最长匹配 + 占用"取要素，
     病例侧按同一套规则归一 —— 两侧规则对称。
     「2 型糖尿病」与「糖尿病」不再并列：「限用于 2 型糖尿病患者」只要求前者，
     病例只写「糖尿病」不会被误判为符合限定条件。
  2. **"没有数据"不等于"不符合"**（R4-B2）：病例侧解析不出任何已登记要素时，
     判 `unknown`（未判定），不出「支付范围不符」线索。
  3. **诊断映射的生效区间参与判定**（R4-B4）：要素词典与诊断映射都按就诊日期过滤；
     同一 local_code 命中多行 → 要素归属不唯一 → `unknown` 并进待办。

四态语义：

  not_restricted 目录条目没有限定支付范围        → 无条件，无线索
  matched        限定要素已覆盖且有交集          → 条件满足，无线索
  not_matched    两侧都已解析且无交集              → 「支付范围不符」线索
  unknown        任一侧无法解析                    → 未判定，不出结论
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import DiagnosisMapping, ScopeElement
from .codes import RULE_SCOPE, SCOPE_VIOLATION

SCOPE_NOT_RESTRICTED = "not_restricted"
SCOPE_MATCHED = "matched"
SCOPE_NOT_MATCHED = "not_matched"
SCOPE_UNKNOWN = "unknown"

_NOISE = re.compile(r"[\s　·、,，;；:：()（）\[\]【】/\\|\-]")
# 条款里出现这些连接词 → 要素之间是"且"关系，不能按"或"判定
_AND_MARKERS = ("且", "并", "同时", "合并", "伴", "不低于", "不高于", "以上", "以及")


def _norm(text: str | None) -> str:
    if not text:
        return ""
    return _NOISE.sub("", str(text)).lower()


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [p.strip() for p in str(value).replace("，", ",").split(",") if p.strip()]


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
        }


def _valid_at(day: date, start: date | None, end: date | None) -> bool:
    if start is not None and day < start:
        return False
    if end is not None and day > end:
        return False
    return True


def load_elements(session: Session, day: date) -> list[ScopeElement]:
    """生效中的要素词典（按就诊日期过滤，R4-B4）。"""
    return [
        el for el in session.scalars(select(ScopeElement)).all()
        if _valid_at(day, el.effective_from, el.effective_to)
    ]


def _terms(element: ScopeElement) -> list[str]:
    return [element.name] + _split(element.aliases)


def match_elements(text: str | None, elements: list[ScopeElement]) -> list[ScopeElement]:
    """在文本里按"最长匹配 + 占用"找要素。

    「限用于 2 型糖尿病患者」+ 词典{2型糖尿病, 糖尿病}：
    「2型糖尿病」先占位（更长），「糖尿病」与它重叠 → 不再并列计入，
    避免宽标签污染窄标签（R4-B3①）。
    """
    if not text:
        return []
    normalized = _norm(text)
    found: list[tuple[int, int, ScopeElement]] = []
    for element in elements:
        for term in _terms(element):
            needle = _norm(term)
            if not needle:
                continue
            start = normalized.find(needle)
            while start != -1:
                found.append((start, start + len(needle), element))
                start = normalized.find(needle, start + 1)
    found.sort(key=lambda x: (x[1] - x[0]), reverse=True)
    taken: list[tuple[int, int]] = []
    picked: list[ScopeElement] = []
    for start, end, element in found:
        if any(not (end <= s or start >= e) for s, e in taken):
            continue
        taken.append((start, end))
        if element not in picked:
            picked.append(element)
    return picked


def case_elements(
    session: Session, diagnoses: list[dict[str, Any]], day: date
) -> tuple[set[str], list[str], bool, bool]:
    """病例诊断要素。

    返回 (要素编码集合, 明细, 是否可解析, 是否归属不唯一)。
    可解析 = 至少一个诊断解析出至少一个已登记要素；否则判未判定（R4-B2）。
    """
    elements = load_elements(session, day)
    codes: set[str] = set()
    details: list[str] = []
    ambiguous = False

    for item in diagnoses or []:
        name = str(item.get("name") or "").strip()
        icd_code = str(item.get("icd_code") or "").strip()
        local_code = str(item.get("local_code") or "").strip()
        tags = _split(item.get("tags"))

        rows: list[DiagnosisMapping] = []
        if local_code:
            rows = [
                r for r in session.scalars(
                    select(DiagnosisMapping).where(DiagnosisMapping.local_code == local_code)
                ).all()
                if _valid_at(day, r.effective_from, r.effective_to)
            ]
            if len(rows) > 1:
                ambiguous = True
                details.append(f"{local_code}→多行有效映射（要素归属不唯一）")
                continue
        elif icd_code:
            rows = [
                r for r in session.scalars(
                    select(DiagnosisMapping).where(DiagnosisMapping.icd_code == icd_code)
                ).all()
                if _valid_at(day, r.effective_from, r.effective_to)
            ]
            if len(rows) > 1:
                ambiguous = True
                details.append(f"{icd_code}→多行有效映射（要素归属不唯一）")
                continue

        row_tags: list[str] = list(tags)
        for row in rows:
            row_tags.extend(_split(row.scope_tags))
            if row.icd_code:
                row_tags.append(row.icd_code)

        # 诊断名 / ICD 码 / 映射标签 统一按同一套规则归一为要素编码
        for chunk in ([name] if name else []) + row_tags:
            matched = match_elements(chunk, elements)
            if matched:
                for el in matched:
                    codes.add(el.code)
                details.append(f"{chunk}→{'/'.join(el.code for el in matched)}")
            elif chunk:
                details.append(f"{chunk}→未匹配到已登记要素")

    resolvable = bool(codes)
    return codes, details, resolvable, ambiguous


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

    elements = load_elements(session, day)
    required = match_elements(text, elements)
    if not required:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            reason="限定条款涉及的要素未登记进要素词典，无法判断是否满足（未判定，不出结论）",
        )

    relation = None
    if any(marker in text for marker in _AND_MARKERS):
        relation = "AND?"
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            relation=relation,
            reason="限定条款含「且/合并/伴」等连接词，要素关系不是「或」，不做判定（未判定）",
        )
    if len(required) > 1 and not any(mark in text for mark in ("、", ",", "，")):
        # 多个要素但没有明确枚举分隔 → 关系不明（可能是"且"），不按"或"判（R4-B3③）
        relation = "AND?"
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            relation=relation,
            reason="限定条款出现多个要素但无明确枚举分隔，关系不明（未判定）",
        )

    case_codes, details, resolvable, ambiguous = case_elements(session, diagnoses, day)
    if ambiguous:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            case_elements=tuple(sorted(case_codes)),
            reason="诊断映射命中多行，要素归属不唯一（未判定）",
        )
    if not resolvable:
        return ScopeEvaluation(
            state=SCOPE_UNKNOWN,
            restriction_text=text,
            required=tuple(el.code for el in required),
            required_names=tuple(el.name for el in required),
            case_elements=(),
            reason="病例诊断要素缺失或无法解析到已登记要素，未判定（没有数据不等于不符合）",
        )

    required_codes = {el.code for el in required}
    hit = required_codes & case_codes
    missed = required_codes - case_codes
    if hit:
        return ScopeEvaluation(
            state=SCOPE_MATCHED,
            restriction_text=text,
            required=tuple(sorted(required_codes)),
            required_names=tuple(el.name for el in required),
            hit=tuple(sorted(hit)),
            missed=tuple(sorted(missed)),
            case_elements=tuple(sorted(case_codes)),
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
            "case_elements": sorted(case_codes),
            "diagnosis_mapping": details,
        },
    }
    return ScopeEvaluation(
        state=SCOPE_NOT_MATCHED,
        restriction_text=text,
        required=tuple(sorted(required_codes)),
        required_names=tuple(el.name for el in required),
        hit=(),
        missed=tuple(sorted(missed)),
        case_elements=tuple(sorted(case_codes)),
        reason="限定条件要求的要素在病例诊断中均未出现",
        clue=clue,
    )
