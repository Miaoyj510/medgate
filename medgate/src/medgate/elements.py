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
import unicodedata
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


def norm_with_map(text: str | None) -> tuple[str, list[int]]:
    """归一 + 每个归一字符对应的**原文下标**。

    语气判定要在**原文**上找标记（「2 型糖尿病」这种词内带空格的写法，
    归一后位置对不上原文），所以归一时把位置映射一起带出来（R11-Z-3）。

    **必须逐字枚举原文**（R12-Z-1''）：此前是
    `for index, ch in enumerate(halfwidth(text))` —— `halfwidth()` 会**删掉空白**
    （长度变了），拿它的下标去索引**含空白的原文**，从第一个空格起整体左偏。
    真实病历里「2 型糖尿病」「冠心病 PCI 术后」这类带空格的写法极常见，
    后果是语气窗口错位 → 否定漏判（放行向，最坏方向）。
    """
    if not text:
        return "", []
    out: list[str] = []
    positions: list[int] = []
    for index, ch in enumerate(str(text)):
        if ch.isspace():
            continue
        expanded = unicodedata.normalize("NFKC", ch)
        if _NOISE.match(expanded):
            continue
        # NFKC 可能把一个字符展开成多个（如 ㍿ → 株式会社）：
        # 展开后的字符都指向**同一个原文下标**。
        for piece in expanded:
            out.append(piece.lower())
            positions.append(index)
    return "".join(out), positions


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


# 病例诊断里的**否定**与**疑似**标记（R10-B9）
#
# 「无2型糖尿病」「排除2型糖尿病」「患者否认糖尿病史」「2型糖尿病?」
# 「疑似2型糖尿病」「2型糖尿病待排」——这些诊断表达的是
# "**没有**这个病"或"**不确定**有没有这个病"，
# 不是"有这个病"。
#
# 此前 match_elements 是纯子串查找，把它们一律当命中 →
# 一条"排除X"的诊断会让限定支付范围与适应症判定**放行**。
# 方向是放行，所以这是最坏的一类缺陷。
#
# 两类标记的处理**不同**，不能混：
#   否定 → 要素**确定不存在** → 不计入命中（判"不符"是确定结论）
#   疑似 → 要素**成不成立不确定** → 不计入命中，且标记为疑似，
#           下游按 CR-1「不确定取更不出结论的一侧」判**未判定**，
#           而不是"不符"
#
# **只作用于病例侧**。条款侧（"限用于 2 型糖尿病患者"）不做否定判断——
# 条款里的"无"字（如"无特殊限制"）不是否定某个要素。

_NEGATION_MARKERS = ("无", "否认", "排除", "不伴", "未见", "除外", "非", "未")
_SUSPICION_MARKERS = ("疑似", "可能", "待排", "待查", "考虑", "待定", "？", "?")

# 标记分**前置**与**后置**两类（R14-B2②）：
#   · 前置 = 写在要素**之前**、修饰它后面的词（「疑似2型糖尿病」「无高血压」）；
#   · 后置 = 紧跟在要素**之后**（「2型糖尿病？」「2型糖尿病待排」）。
# 此前 after 窗口把**全部**疑似标记都算进去，于是
# 「2型糖尿病疑似房颤」里的「疑似」被当成 2 型糖尿病的后置标记 ——
# 它修饰的是**房颤**，2 型糖尿病被降级成疑似（覆盖率损失 + 人工量）。
_SUSPICION_PREFIX = ("疑似", "可能", "待排", "待查", "考虑", "待定")
# 「可能」只作前置（「可能2型糖尿病」）；「2型糖尿病可能房颤」里的「可能」
# 修饰的是**房颤** —— 作后置会把前一个要素误降级（R14-B2② 实测形状）。
_SUSPICION_POSTFIX = ("？", "?", "待排", "待查", "待定")

# 标记与要素之间的最大间隔（归一后已去空白，标记紧贴要素最常见）
_MARKER_WINDOW = 4

# 诊断**并列分隔符**：语气判定遇到它就截断（R11-Z-3）。
# 真实病历常把并列诊断写在一个字段里（「无高血压，2型糖尿病」），
# 此前在**去分隔符的整串**上开窗，上一条诊断的「无」会串到下一条要素上 ——
# 同一条内容，HIS 写成一行还是两行，结论就不同。
#
# **换行也是分隔符**（R14-B2①）：出院小结 / 诊断列表常一行一条诊断，
# 「无疟\n2型糖尿病」此前因为前项「疟」不在要素词典里（不产生命中、
# 下界不推进）而把「无」串到 2 型糖尿病上 → 确定不符的**误拦**线索。
_SEGMENT_BREAK = re.compile(r"[、，,;；。\n\r]")

# **空白是软分隔符**（R14-B2①）：「无疟 2型糖尿病」这种并列诊断也要截断。
# 早先不敢用空白做分隔符，理由是「限用于 2 型糖尿病患者」会被切碎 ——
# 那条理由**不成立**：要素**匹配**在归一串（已去空白）上做，
# `_SEGMENT_BREAK` 只作用于**语气窗口**，与条款命中无关。
#
# 但不能一律截断：「否认 2型糖尿病」里的空白**不是**并列诊断的分隔，
# 标记「否认」修饰的正是空白后面的词。判据：
#   · 空白**前**那个词若以语气标记结尾 → 标记修饰后面的词，**不截断**；
#   · 否则（无疟 / 无高血压 / 疟疾待排）→ 是并列诊断之间的空白，**截断**。
_WHITESPACE = re.compile(r"\s")


def _ends_with_marker(token: str) -> bool:
    """词尾是不是语气标记（「否认」「患者否认」→ True；「无疟」「无高血压」→ False）。"""
    return any(token.endswith(m) for m in _NEGATION_MARKERS + _SUSPICION_PREFIX)


def _only_postfix_markers(token: str) -> bool:
    """词是否**只**由后置标记组成（「待排」「？待排」→ True；「待排疟疾」→ False）。"""
    rest = token
    for marker in sorted(_SUSPICION_POSTFIX, key=len, reverse=True):
        rest = rest.replace(marker, "")
    return rest == ""


@dataclass(frozen=True)
class ElementHit:
    """一次要素命中及其**语气状态**。"""

    element: ScopeElement
    state: str = "confirmed"      # confirmed / negated / suspected


def _marker_before(text: str, start: int, floor: int = 0) -> str:
    """命中起点之前的窗口文本（用于找否定/疑似标记）。

    **遇到并列分隔符即截断**（R11-Z-3）：「无高血压，2型糖尿病」里
    2 型糖尿病之前的窗口是「，」之后的部分（空）→ 不会串到上一条诊断的「无」。

    `floor` = **上一个命中的结束位置**（R12-Z-1''）：语气标记属于它直接修饰的
    那个要素，不该越过上一个要素去串味。此前窗口只看**字符数**，
    于是 `无房颤 2型糖尿病` 里的「无」会飘到 2 型糖尿病上 ——
    串不串味取决于要素名字的**长度**（"无高血压 " 恰好 5 字、"无房颤 " 只有 4 字），
    这与评审实测到的"5/7 形状错"同族。

    **换行与空白也是分隔符**（R14-B2①）：前项是**未登记要素**时不会产生命中，
    `floor` 推不动，只能靠分隔符截断 —— 「无疟\n2型糖尿病」「无疟 2型糖尿病」
    里的「无」修饰的是前项，不是 2 型糖尿病。
    空白是**软**分隔：空白前的词若以语气标记结尾（「否认 2型糖尿病」），
    说明标记修饰的正是空白后面的词，不截断。
    """
    limit = max(0, start - _MARKER_WINDOW)
    segment_start = limit
    i = start - 1
    while i >= limit:
        ch = text[i]
        if _SEGMENT_BREAK.match(ch):
            segment_start = i + 1
            break
        if _WHITESPACE.match(ch):
            j = i - 1
            while j >= 0 and not (_SEGMENT_BREAK.match(text[j]) or _WHITESPACE.match(text[j])):
                j -= 1
            if not _ends_with_marker(text[j + 1:i]):
                segment_start = i + 1
                break
        i -= 1
    return text[max(segment_start, floor):start]


def _marker_after(text: str, end: int, ceiling: int | None = None) -> str:
    """命中终点之后的窗口文本（"2型糖尿病?" 这类**后置**标记）。

    `ceiling` = **下一个命中的起点**（R14-B2②）：后置标记属于它紧跟的那个要素，
    窗口不得越过下一个要素 —— 「2型糖尿病疑似房颤」里「疑似」修饰的是房颤。
    只认**后置**标记（`_SUSPICION_POSTFIX`），前置标记不参与 after 窗口。

    空白同样是软分隔：空白**后**那个词若只由后置标记组成（「2型糖尿病 待排」）
    则继续；否则（「2型糖尿病 疟疾待排」）截断。
    """
    limit = min(len(text), end + _MARKER_WINDOW)
    if ceiling is not None:
        limit = min(limit, ceiling)
    segment_end = limit
    i = end
    while i < limit:
        ch = text[i]
        if _SEGMENT_BREAK.match(ch):
            segment_end = i
            break
        if _WHITESPACE.match(ch):
            j = i + 1
            while j < len(text) and not (_SEGMENT_BREAK.match(text[j]) or _WHITESPACE.match(text[j])):
                j += 1
            token = text[i + 1:j]
            if not (token and _only_postfix_markers(token)):
                segment_end = i
                break
        i += 1
    return text[end:segment_end]


def match_elements_detailed(
    text: str | None, elements: list[ScopeElement]
) -> list[ElementHit]:
    """找要素，并标注每个命中的**语气状态**（确认 / 否定 / 疑似）。

    命中规则与 `match_elements` 完全一致（最长匹配 + 占用），
    额外做一件事：看命中位置**前后**有没有否定/疑似标记。
    """
    if not text:
        return []
    original = str(text)
    normalized, positions = norm_with_map(original)
    if not normalized:
        return []
    per_code: dict[str, set[str]] = {}
    order: list[str] = []
    by_code: dict[str, ScopeElement] = {el.code: el for el in elements}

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
    # ---- 第一遍：按"最长匹配 + 占用"定下真正采用的命中 ----
    taken: list[tuple[int, int]] = []
    accepted: list[tuple[int, int, ScopeElement]] = []
    for start, end, _code, element in found:
        if any(not (end <= s or start >= e) for s, e in taken):
            continue
        taken.append((start, end))
        # 标记窗口在**原文**上取（归一位置 → 原文下标）
        o_start = positions[start]
        o_end = positions[end - 1] + 1
        accepted.append((o_start, o_end, element))

    # ---- 第二遍：按**文本顺序**判定语气 ----
    # 命中是按"长度降序"筛出来的，处理顺序 ≠ 文本顺序；
    # 语气窗口的下界必须是**文本顺序里前一个命中的结束位置**，
    # 否则「无房颤 2型糖尿病」里的「无」会飘到 2 型糖尿病上（R12-Z-1''）。
    accepted.sort(key=lambda item: item[0])
    prev_end = 0
    for index, (o_start, o_end, element) in enumerate(accepted):
        # 下一个命中的起点 = after 窗口的上界（R14-B2②）
        ceiling = accepted[index + 1][0] if index + 1 < len(accepted) else None
        before = _marker_before(original, o_start, floor=prev_end)
        after = _marker_after(original, o_end, ceiling=ceiling)
        prev_end = o_end
        state = "confirmed"
        if (any(marker in before for marker in _SUSPICION_PREFIX)
                or any(marker in after for marker in _SUSPICION_POSTFIX)):
            state = "suspected"
        elif any(marker in before for marker in _NEGATION_MARKERS):
            state = "negated"
        # **同一要素的多次命中都要收进 per_code**（R12-Z-2''）：
        # 此前有 `seen_codes` 提前 continue，同一要素只保留第一次命中 →
        # 「无2型糖尿病，2型糖尿病」整串判 negated（否定赢），
        # 反序「2型糖尿病，无2型糖尿病」判 confirmed ——
        # **结论取决于书写顺序**，而注释白纸黑字写着矛盾要判 suspected。
        # 去掉那行 continue 后，下面的矛盾聚合分支才真正可达。
        per_code.setdefault(element.code, set()).add(state)
        if element.code not in order:
            order.append(element.code)

    picked: list[ElementHit] = []
    for code in order:
        states = per_code[code]
        if "confirmed" in states and states - {"confirmed"}:
            # 同一要素语气矛盾（一条否定、一条确认）→ **不确定**，
            # 由下游按 CR-1「取更不出结论的一侧」处理（R11-Z-3）。
            state = "suspected"
        elif "confirmed" in states:
            state = "confirmed"
        elif "suspected" in states:
            state = "suspected"
        else:
            state = "negated"
        picked.append(ElementHit(element=by_code[code], state=state))
    return picked


def match_elements(text: str | None, elements: list[ScopeElement]) -> list[ScopeElement]:
    """在文本里按"最长匹配 + 占用"找要素。

    「限用于 2 型糖尿病患者」+ 词典{2型糖尿病, 糖尿病}：
    「2型糖尿病」先占位（更长），「糖尿病」与它重叠 → 不再并列计入，
    避免宽标签污染窄标签（R4-B3①）。

    命中顺序确定：同长度时按要素编码升序（R4-B3③）。

    **本函数是纯文本匹配**，不做否定/疑似判断——
    它同时用于条款侧（"限用于 2 型糖尿病患者"），
    那里出现"无"字不代表否定某个要素。
    病例侧请用 `match_elements_detailed`（R10-B9）。
    """
    return [hit.element for hit in match_elements_detailed(text, elements)]


@dataclass(frozen=True)
class CaseElements:
    """病例诊断要素的解析结果。

    `negated_codes` / `suspected_codes` 是 R10-B9 加的：
    病例诊断里的否定与疑似表述**不算命中**，且两类语气不同——
    否定是"确定没有"，疑似是"不确定有没有"。
    """

    codes: frozenset[str] = frozenset()          # 祖先展开后的集合（用于命中判定）
    direct_codes: frozenset[str] = frozenset()   # 直接命中的要素（用于粒度判定）
    details: tuple[str, ...] = ()
    resolvable: bool = False
    ambiguous: bool = False
    governance: tuple[dict[str, Any], ...] = ()
    negated_codes: frozenset[str] = frozenset()   # 诊断明确否认的要素
    suspected_codes: frozenset[str] = frozenset()  # 诊断表述存疑的要素

    @property
    def uncertain(self) -> bool:
        """是否存在**成不成立不确定**的要素（疑似表述）。"""
        return bool(self.suspected_codes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "codes": sorted(self.codes),
            "direct_codes": sorted(self.direct_codes),
            "details": list(self.details),
            "resolvable": self.resolvable,
            "ambiguous": self.ambiguous,
            "negated_codes": sorted(self.negated_codes),
            "suspected_codes": sorted(self.suspected_codes),
        }


def negated_required(
    index: ElementIndex, case: CaseElements, required_codes: set[str]
) -> list[str]:
    """required 中被病例**明确否认**的要素（含祖先方向的否定）。

    「无糖尿病」（父要素 E-DM-DM）在临床上蕴含「无2型糖尿病」——
    否定要**向下**覆盖子要素（R12-S-8''）。此前只做交集，
    「无糖尿病」挡不住「限用于2型糖尿病患者」→ 走"要素缺失→未判定"，
    白白把一个确定结论降级。
    """
    out: list[str] = []
    negated = set(case.negated_codes)
    for code in sorted(required_codes):
        chain = {code} | set(index.ancestors(code))
        if chain & negated:
            out.append(code)
    return out


def contradicted_required(
    index: ElementIndex, case: CaseElements, required_codes: set[str]
) -> list[str]:
    """required 中**既被确认又被明确否认**的要素（矛盾记载）。

    「病史：无糖尿病」+「现病史：2型糖尿病」是矛盾记载
    （模板残留或录入错误）。按 CR-1「不确定取更不出结论的一侧」
    必须判**未判定**进人工 —— 此前费用侧单边判"确定不符"（甚至零线索），
    用药侧单边判"确定命中"，**两闸对同一份病历结论相反**（R12-Z-3''）。
    """
    out: list[str] = []
    negated = set(case.negated_codes)
    confirmed = set(case.codes)
    for code in sorted(required_codes):
        chain = {code} | set(index.ancestors(code))
        if not (chain & negated):
            continue
        if code in confirmed:
            out.append(code)
    return out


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
    negated: set[str] = set()
    suspected: set[str] = set()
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
        #
        # **病例侧要区分语气**（R10-B9）：「无2型糖尿病」「疑似2型糖尿病」
        # 不是"有这个病"。否定与疑似都不计入命中。
        for chunk in ([name] if name else []) + row_tags:
            hits = match_elements_detailed(chunk, list(elements))
            confirmed = [h.element for h in hits if h.state == "confirmed"]
            for hit in hits:
                if hit.state == "negated":
                    negated.add(hit.element.code)
                elif hit.state == "suspected":
                    suspected.add(hit.element.code)
            if confirmed:
                for el in confirmed:
                    codes.add(el.code)
                details.append(f"{chunk}→{'/'.join(el.code for el in confirmed)}")
            elif hits:
                states = {h.state for h in hits}
                label = "否定" if states == {"negated"} else "疑似"
                details.append(
                    f"{chunk}→{'/'.join(h.element.code for h in hits)}（{label}，不计入命中）")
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
        negated_codes=frozenset(negated),
        suspected_codes=frozenset(suspected),
    )
