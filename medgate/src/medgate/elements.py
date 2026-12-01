"""要素词典与要素匹配（1.6 限定支付范围与 1.8 适应症共用的词汇表）。

要素是**有身份的编码对象**（`models.scope.ScopeElement`）：编码、名称、父要素、
别名、生效区间。条款侧与病例侧用**同一套规则**归一，两侧规则对称。

第 5 轮评审补上的三件事：

  1. **父要素参与判定**（R5-B6）：此前 `parent_code` 只入库不参与比对，
     条款写大类（"限用于糖尿病患者"）、病例写具体子型（"2型糖尿病"）一律判
     "支付范围不符"——真实目录条款大量写大类，这条会**批量产生误拒线索**。
     现在病例侧命中要素后向上展开到全部祖先，父条款被子要素满足。
  2. **命中顺序确定**（R4-B3③）：此前 `load_elements` 无 `ORDER BY`，
     同长度重叠命中时取到谁取决于数据库返回顺序。现在按编码排序，
     匹配时按（长度降序，编码升序）稳定取舍。
  3. **词典自身的问题要能被看见**（R5-B6）：父要素缺失或成环时，
     该要素的祖先关系不可信 → 判未判定并进治理待办，不退化成"不符"。

为什么要素词典可以跨两个闸门共用：它是**临床词汇表**，不是医保目录。
PRD 9.4 禁止的是"闸门二读目录""闸门一读说明书"，共用一份要素编码表
不违反任何一条（闸门二仍然不读目录条目、闸门一仍然不读说明书）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .common.text import halfwidth
from .common.time import valid_at
from .models import DiagnosisMapping, ScopeElement

_NOISE = re.compile(r"[\s　·、,，;；:：()（）\[\]【】/\\|\-]")


def norm(text: str | None) -> str:
    """归一：全角→半角、去空白与分隔符、大小写统一（R6-S6）。"""
    if not text:
        return ""
    return _NOISE.sub("", halfwidth(str(text))).lower()


def split_terms(value: str | None) -> list[str]:
    """逗号 / 中文逗号分隔的列表。"""
    if not value:
        return []
    return [p.strip() for p in str(value).replace("，", ",").split(",") if p.strip()]


@dataclass(frozen=True)
class ElementIndex:
    """某一天的要素词典视图。"""

    elements: tuple[ScopeElement, ...] = ()
    by_code: dict[str, ScopeElement] = None  # type: ignore[assignment]
    governance: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if self.by_code is None:
            object.__setattr__(self, "by_code", {el.code: el for el in self.elements})

    def ancestors(self, code: str) -> tuple[str, ...]:
        """某要素的全部祖先编码（不含自身）；成环时停止并返回已走过的部分。"""
        chain: list[str] = []
        seen = {code}
        current = self.by_code.get(code)
        while current is not None and current.parent_code:
            parent = current.parent_code
            if parent in seen:
                break
            chain.append(parent)
            seen.add(parent)
            current = self.by_code.get(parent)
        return tuple(chain)

    def expand(self, codes: set[str] | frozenset[str]) -> set[str]:
        """把要素集合向上展开到祖先闭包（父条款被子要素满足）。"""
        out: set[str] = set()
        for code in codes:
            out.add(code)
            out.update(self.ancestors(code))
        return out


def load_index(session: Session, day: date) -> ElementIndex:
    """生效中的要素词典（按就诊日期过滤 + 按编码排序）。"""
    rows = [
        el for el in session.scalars(
            select(ScopeElement).order_by(ScopeElement.code)
        ).all()
        if valid_at(day, el.effective_from, el.effective_to)
    ]
    by_code = {el.code: el for el in rows}
    governance: list[dict[str, Any]] = []
    for el in rows:
        parent = el.parent_code
        if not parent:
            continue
        if parent not in by_code:
            governance.append({
                "code": el.code,
                "name": el.name,
                "reason": f"父要素 {parent} 不在生效词典内",
                "hint": "补录父要素或修正 parent_code",
            })
            continue
        # 成环检测
        seen = {el.code}
        cursor = el
        while cursor.parent_code:
            if cursor.parent_code in seen:
                governance.append({
                    "code": el.code,
                    "name": el.name,
                    "reason": f"父要素链成环（{el.code} → {cursor.parent_code}）",
                    "hint": "修正要素父子关系",
                })
                break
            seen.add(cursor.parent_code)
            cursor = by_code.get(cursor.parent_code)
            if cursor is None:
                break
    return ElementIndex(elements=tuple(rows), by_code=by_code,
                        governance=tuple(governance))


def element_terms(element: ScopeElement) -> list[str]:
    """要素的可匹配词：名称 + 别名。"""
    return [element.name] + split_terms(element.aliases)


def match_elements(text: str | None, elements: list[ScopeElement]) -> list[ScopeElement]:
    """在文本里按"最长匹配 + 占用"找要素。

    「限用于 2 型糖尿病患者」+ 词典{2型糖尿病, 糖尿病}：
    「2型糖尿病」先占位（更长），「糖尿病」与它重叠 → 不再并列计入，
    避免宽标签污染窄标签（R4-B3①）。

    命中顺序确定：同长度时按要素编码升序（R4-B3③）。
    """
    if not text:
        return []
    normalized = norm(text)
    found: list[tuple[int, int, str, ScopeElement]] = []
    for element in elements:
        for term in element_terms(element):
            needle = norm(term)
            if not needle:
                continue
            start = normalized.find(needle)
            while start != -1:
                found.append((start, start + len(needle), element.code, element))
                start = normalized.find(needle, start + 1)
    found.sort(key=lambda x: (-(x[1] - x[0]), x[2]))
    taken: list[tuple[int, int]] = []
    picked: list[ScopeElement] = []
    for start, end, _code, element in found:
        if any(not (end <= s or start >= e) for s, e in taken):
            continue
        taken.append((start, end))
        if element not in picked:
            picked.append(element)
    return picked


@dataclass(frozen=True)
class CaseElements:
    """病例诊断要素的解析结果。"""

    codes: frozenset[str] = frozenset()          # 祖先展开后的集合（用于命中判定）
    direct_codes: frozenset[str] = frozenset()   # 直接命中的要素（用于粒度判定）
    details: tuple[str, ...] = ()
    resolvable: bool = False
    ambiguous: bool = False
    governance: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "codes": sorted(self.codes),
            "direct_codes": sorted(self.direct_codes),
            "details": list(self.details),
            "resolvable": self.resolvable,
            "ambiguous": self.ambiguous,
        }


def case_elements(
    session: Session,
    diagnoses: list[dict[str, Any]],
    day: date,
    index: ElementIndex | None = None,
) -> CaseElements:
    """病例诊断要素（诊断名 / ICD 码 / 映射标签 → 要素编码）。

    · 可解析 = 至少一个诊断解析出至少一个已登记要素；否则判未判定（R4-B2）；
    · 命中多行映射 → 归属不唯一 → 未判定（R4-B4）；
    · 命中后向上展开祖先，父条款可被子要素满足（R5-B6）。
    """
    elements = index.elements if index is not None else load_index(session, day).elements
    codes: set[str] = set()
    details: list[str] = []
    ambiguous = False

    for item in diagnoses or []:
        name = str(item.get("name") or "").strip()
        icd_code = str(item.get("icd_code") or "").strip()
        local_code = str(item.get("local_code") or "").strip()
        tags = split_terms(item.get("tags"))

        rows: list[DiagnosisMapping] = []
        if local_code:
            rows = [
                r for r in session.scalars(
                    select(DiagnosisMapping).where(DiagnosisMapping.local_code == local_code)
                ).all()
                if valid_at(day, r.effective_from, r.effective_to)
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
                if valid_at(day, r.effective_from, r.effective_to)
            ]
            if len(rows) > 1:
                ambiguous = True
                details.append(f"{icd_code}→多行有效映射（要素归属不唯一）")
                continue

        row_tags: list[str] = list(tags)
        for row in rows:
            row_tags.extend(split_terms(row.scope_tags))
            if row.icd_code:
                row_tags.append(row.icd_code)

        # 诊断名 / ICD 码 / 映射标签 统一按同一套规则归一为要素编码
        for chunk in ([name] if name else []) + row_tags:
            matched = match_elements(chunk, list(elements))
            if matched:
                for el in matched:
                    codes.add(el.code)
                details.append(f"{chunk}→{'/'.join(el.code for el in matched)}")
            elif chunk:
                details.append(f"{chunk}→未匹配到已登记要素")

    expanded = index.expand(codes) if index is not None else set(codes)
    return CaseElements(
        codes=frozenset(expanded),
        direct_codes=frozenset(codes),
        details=tuple(details),
        resolvable=bool(codes),
        ambiguous=ambiguous,
        governance=index.governance if index is not None else (),
    )
