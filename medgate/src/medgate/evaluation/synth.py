"""四层对照评测集的合成构造（增量 1.14，PRD 9.9）。

**这个公开数据集不存在**：已公开的语料各自覆盖单层或双层，没有任何一个把
「诊疗记录 + 收费明细 + 对应目录版本 + 对应规则版本」按四层对齐打包。
因此本项目用**合成构造**（PRD 9.9.2 的 C1~C5）自建评测集。

合成七步里，本模块实现可确定性的五步：

  C1 骨架生成   以目录条目为种子反推病例骨架（满足/不满足限定支付范围）
  C2 语义扰动   同义改写、全角数字、缩写（"文本不像但语义一样"）
  C3 跨层错配   记录与明细不符 / 明细药品不在目录 / 规则命中但限定条件未满足
  C4 版本错配   旧目录 + 新规则 / 跨省 / 跨年
  C5 负样本     完全合规 / 信息缺失 / 权限不可见

每条样本带**金标**（该报什么、不该报什么、是否应被阻断、覆盖率应为多少），
评测时逐条比对。金标随样本冻结在 `expectation` 里，不随判定结果变化。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..elements import load_index
from ..models import CatalogEntry

# 四层（PRD 9.9.3）
LAYER_L1 = "L1 目录对齐层"
LAYER_L2 = "L2 支付范围层"
LAYER_L3 = "L3 编码与费用层"
LAYER_L4 = "L4 规则与用药层"
LAYERS = (LAYER_L1, LAYER_L2, LAYER_L3, LAYER_L4)

# 合成步骤标签
TAG_C1 = "C1 骨架生成"
TAG_C2 = "C2 语义扰动"
TAG_C3 = "C3 跨层错配"
TAG_C4 = "C4 版本错配"
TAG_C5 = "C5 负样本"


@dataclass
class EvalSample:
    """一条四层对照样本与它的金标。"""

    sample_id: str
    layer: str
    case: dict[str, Any]
    expectation: dict[str, Any]
    tags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "layer": self.layer,
            "case": self.case,
            "expectation": self.expectation,
            "tags": list(self.tags),
        }


def _case(region: str, service_date: str, **parts: Any) -> dict[str, Any]:
    base = {
        "case_id": "",
        "region": region,
        "service_date": service_date,
        "lines": [],
        "prescriptions": [],
        "allergies": ["青霉素"],
        "diagnoses": [],
    }
    base.update(parts)
    return base


def _elements_for(entry: CatalogEntry, index) -> list[str]:
    """目录限定条款涉及的要素编码（用于反推病例骨架）。"""
    from ..elements import match_elements
    return [el.code for el in match_elements(entry.restriction_text or "", list(index.elements))]


def build_evaluation_set(
    session: Session,
    *,
    region: str = "江西-南昌",
    service_date: str = "2026-03-14",
    catalog_version: str = "NRDL-2025",
) -> list[EvalSample]:
    """构造评测集（确定性：同一份目录产出同一批样本）。"""
    from datetime import date as _date

    day = _date.fromisoformat(service_date)
    index = load_index(session, day)
    entries = session.scalars(
        select(CatalogEntry).where(CatalogEntry.catalog_version == catalog_version)
        .order_by(CatalogEntry.id)
    ).all()
    local_codes = _local_codes(session)
    priced = _priced_entries(session)
    priced_with_unit = _priced_entries_with_unit(session)
    samples: list[EvalSample] = []
    counter = 0

    def _next_id(prefix: str) -> str:
        nonlocal counter
        counter += 1
        return f"{prefix}-{counter:03d}"

    for entry in entries:
        if not entry.generic_name:
            continue
        # 只为"能查到底"的条目造样本：有院内码映射、有支付标准。
        # 否则样本的期望结论本身就说不清（金标不可信 = 评测无意义）。
        local_code = local_codes.get(entry.generic_name)
        if not local_code or entry.id not in priced:
            continue
        codes = _elements_for(entry, index)
        spec = entry.spec or ""
        limit, limit_unit = priced_with_unit[entry.id]
        line = {
            "line_ref": "L1", "local_code": local_code, "name": entry.generic_name,
            "spec": spec, "price": float(limit),
            # 计价单位取**价格标准的计价单位**：单位不可比 → 限价不可判定
            # （FR-COST-03），样本要测的是"超限"，必须先可比。
            "unit": limit_unit or "片",
        }

        # --- L2 支付范围层：限定要素满足 → 不出线索 ---
        if codes:
            samples.append(EvalSample(
                sample_id=_next_id("L2"),
                layer=LAYER_L2,
                case=_case(
                    region, service_date,
                    case_id="EVAL-L2-HIT",
                    lines=[dict(line)],
                    diagnoses=[{"name": _element_name(index, codes[0])}],
                ),
                expectation={
                    "expect_clue_categories": [],
                    "expect_no_clue": True,
                    "expect_blocked": False,
                    "expect_undetermined": False,
                    "note": "限定要素满足，不应出支付范围不符线索",
                },
                tags=(TAG_C1,),
            ))
            # --- C3 跨层错配：限定条件未满足 → 应出线索 ---
            # 诊断必须落在**已登记的另一个要素**上：解析不出来的诊断按 CR-1
            # 判未判定，"没有数据 ≠ 不符合"（R10 前端交付时发现的金标口径缺陷）。
            other_code = _other_element(index, codes)
            if other_code is not None:
                samples.append(EvalSample(
                    sample_id=_next_id("L2"),
                    layer=LAYER_L2,
                    case=_case(
                        region, service_date,
                        case_id="EVAL-L2-MISS",
                        lines=[dict(line)],
                        diagnoses=[{"name": _element_name(index, other_code)}],
                    ),
                    expectation={
                        "expect_clue_categories": ["支付范围不符"],
                        "expect_no_clue": False,
                        "expect_blocked": False,
                        "expect_undetermined": False,
                        "note": (f"限定要素 {codes[0]} 未满足（诊断为已登记的 "
                                 f"{other_code}），应出支付范围不符线索"),
                    },
                    tags=(TAG_C1, TAG_C3),
                ))
            # --- C2 语义扰动：全角数字 + 缩写，语义不变 ---
            samples.append(EvalSample(
                sample_id=_next_id("L2"),
                layer=LAYER_L2,
                case=_case(
                    region, service_date,
                    case_id="EVAL-L2-PERTURB",
                    lines=[dict(line)],
                    diagnoses=[{"name": _perturbed_name(index, codes[0])}],
                ),
                expectation={
                    "expect_clue_categories": [],
                    "expect_no_clue": True,
                    "expect_blocked": False,
                    "expect_undetermined": False,
                    "note": "语义扰动后结论不变（仍应满足限定条件）",
                },
                tags=(TAG_C1, TAG_C2),
            ))

        # --- L3 编码与费用层：超限 → 应出限价不符 ---
        # 限定条款涉及的条目要**同时给出满足条款的诊断**：
        # 否则支付范围维度判未判定 → 整行记未判定，"超限"这条本意就被淹没了。
        samples.append(EvalSample(
            sample_id=_next_id("L3"),
            layer=LAYER_L3,
            case=_case(
                region, service_date,
                case_id="EVAL-L3-OVER",
                lines=[dict(line, price=round(float(limit) * 10, 4))],
                diagnoses=([{"name": _element_name(index, codes[0])}] if codes else []),
            ),
            expectation={
                "expect_clue_categories": ["限价不符"],
                "expect_no_clue": False,
                "expect_blocked": False,
                "expect_undetermined": False,
                "note": "单价明显高于支付标准（单位可比），应出限价不符线索",
            },
            tags=(TAG_C1,),
        ))


    # --- L1 目录对齐层：明细药品不在目录（只造一条）---
    samples.append(EvalSample(
        sample_id=_next_id("L1"),
        layer=LAYER_L1,
        case=_case(
            region, service_date,
            case_id="EVAL-L1-NOTFOUND",
            lines=[{"line_ref": "L1", "name": "目录里没有的药", "spec": "1g",
                    "price": 1.0, "unit": "片"}],
        ),
        expectation={
            # 该明细**既无院内码也无医保码** → 编码层必然出一条「信息缺失」
            # （FR-COST-04 五类之一）。金标此前只列「目录不符」，漏标一条。
            "expect_clue_categories": ["目录不符", "信息缺失"],
            "expect_no_clue": False,
            "expect_blocked": False,
            # 目录里没有这个药 → 甲乙类 / 支付范围 / 限价 / 编码四项**无法对照**
            # → 该条目记未判定（FR-COST-05「未判定条目数及逐条原因」），
            # 但已出的线索仍要保留。口径已登记为待确认项。
            "expect_undetermined": True,
            "note": ("目录存在性对照已完成（结论=目录不符）、编码对照已完成"
                     "（结论=信息缺失）；甲乙类 / 支付范围 / 限价三项因无目录条目"
                     "无从对照 → 该条目记未判定"),
        },
        tags=(TAG_C1, TAG_C3),
    ))

    # --- C4 版本错配：案件声明版本与解析结果不一致 → 必须阻断 ---
    samples.append(EvalSample(
        sample_id=_next_id("L4"),
        layer=LAYER_L4,
        case=_case(
            region, service_date,
            case_id="EVAL-C4-VERSION",
            lines=[],
            declared_catalog_version="NRDL-2024",
        ),
        expectation={
            "expect_clue_categories": [],
            "expect_no_clue": True,
            "expect_blocked": True,
            "expect_undetermined": False,
            "note": "版本声明冲突应触发 HB-1 阻断，不得降级放行",
        },
        tags=(TAG_C4,),
    ))

    # --- C5 负样本：完全合规 ---
    clean_case = _case(
        region, service_date,
        case_id="EVAL-C5-CLEAN",
        lines=[{"line_ref": "L1", "local_code": "XY0003", "name": "地高辛片",
                "spec": "0.25mg", "price": 0.20, "unit": "片"}],
        diagnoses=[{"name": "心力衰竭"}],
    )
    samples.append(EvalSample(
        sample_id=_next_id("L5"),
        layer=LAYER_L3,
        case=clean_case,
        expectation={
            "expect_clue_categories": [],
            # 合规样本**允许**出提示类线索（黑框警告是提示，不是违规认定）：
            # PRD 把线索分成违规 / 提示 / 候选三组（R5-S2），
            # 负样本的期望是"不出**违规类**线索"，不是"一条都不出"。
            "expect_no_violation": True,
            # 但豁免**有上限**：地高辛说明书没有黑框警告 → 提示类线索上限为 0。
            # 上限来自说明书数据，不是实现跑出来的（R11-Z-7）。
            "expect_max_non_violation": _expected_advisory_count(session, clean_case),
            "expect_no_clue": True,
            "expect_blocked": False,
            "expect_undetermined": False,
            "note": "合规样本不应出违规类线索（提示类允许，但有上限）",
        },
        tags=(TAG_C5,),
    ))

    # --- C5 空样本：信息缺失 → 未判定，而不是"没问题" ---
    empty_case = _case(
        region, service_date,
        case_id="EVAL-C5-EMPTY",
        prescriptions=[{"rx_ref": "RX1", "name": "二甲双胍缓释片",
                        "dosage_form": "片剂", "spec": "0.5g",
                        "dose": 500, "dose_unit": "mg", "dose_basis": "daily"}],
        allergies=None,
    )
    samples.append(EvalSample(
        sample_id=_next_id("L5"),
        layer=LAYER_L4,
        case=empty_case,
        expectation={
            "expect_clue_categories": [],
            # 同上：提示类线索允许出现，"未判定"指的是**过敏史维度**没数据
            "expect_no_violation": True,
            # 二甲双胍说明书有黑框警告 → 提示类线索上限为 1（数据推导，非实现输出）
            "expect_max_non_violation": _expected_advisory_count(session, empty_case),
            "expect_no_clue": True,
            "expect_blocked": False,
            "expect_undetermined": True,
            "note": "未提供过敏史应判未判定，不得读成'无问题'",
        },
        tags=(TAG_C5,),
    ))

    return samples


def _local_codes(session: Session) -> dict[str, str]:
    """通用名 → 院内码（只取主用映射）。"""
    from ..models import MAPPING_DRUG, CodeMappingLink
    rows = session.scalars(
        select(CodeMappingLink).where(
            CodeMappingLink.mapping_type == MAPPING_DRUG,
            CodeMappingLink.is_primary.is_(True),
        )
    ).all()
    return {row.local_name: row.local_code for row in rows if row.local_name}


def _priced_entries(session: Session) -> dict[int, Any]:
    """目录条目 id → 支付标准限价（只取限价公开且有值的）。

    **计价单位必须一起取**（R10 前端交付时发现的金标构造缺陷）：
    评测样本此前把明细单位硬编码成「片」，而价格标准的计价单位逐药不同
    （阿莫西林是「粒」）。单位不可比 → 限价**不可判定**（FR-COST-03），
    于是"超限应出限价不符"这条样本永远判成未判定 —— **金标与 PRD 口径不符**，
    不是实现错了。
    """
    return {entry_id: value for entry_id, (value, _unit)
            in _priced_entries_with_unit(session).items()}


def _priced_entries_with_unit(session: Session) -> dict[int, tuple[Any, str]]:
    """目录条目 id → (支付标准限价, 计价单位)。"""
    from ..models import PriceStandard
    rows = session.scalars(
        select(PriceStandard).where(PriceStandard.limit_price.isnot(None))
    ).all()
    out: dict[int, tuple[Any, str]] = {}
    for row in rows:
        out.setdefault(row.catalog_entry_id, (row.limit_price, row.unit or ""))
    return out


def _case_day(case: dict[str, Any]):
    """病例的就诊日期（用于按生效版本过滤说明书）。解析不了返回 None。"""
    from datetime import date as _date

    raw = str(case.get("service_date") or "").strip()
    if not raw:
        return None
    try:
        return _date.fromisoformat(raw)
    except ValueError:
        return None


def _expected_advisory_count(session: Session, case: dict[str, Any]) -> int:
    """该病例按**说明书数据**应产生的提示类线索数（有黑框警告的处方数）。

    负样本的金标必须声明"最多允许几条提示类线索"（R11-Z-7）：
    否则一个坏实现狂造提示类线索也能自证豁免 —— 评测门在负样本维度上
    永远通过。数字来自说明书数据，不是实现跑出来的。
    """
    from ..models import DrugLabel

    names = {
        str(rx.get("name") or "").strip()
        for rx in (case.get("prescriptions") or [])
    }
    names.discard("")
    if not names:
        return 0
    # **按生效版本去重**（R12-S-10''）：同名通用名的说明书可能有多条版本，
    # 逐条累加会把上限抬高 —— 判定侧只按就诊日取**一个生效版本**，
    # 金标口径必须与判定侧同口径，否则上限形同虚设。
    from ..common.time import valid_at

    day = _case_day(case)
    by_name: dict[str, bool] = {}
    for label in session.scalars(select(DrugLabel)).all():
        if label.generic_name not in names:
            continue
        if day is not None and not valid_at(day, label.effective_from, label.effective_to):
            continue
        has_warning = bool((label.boxed_warning or "").strip())
        by_name[label.generic_name] = by_name.get(label.generic_name, False) or has_warning
    return sum(1 for flag in by_name.values() if flag)


def _other_element(index, required: list[str]) -> str | None:
    """找一个**已登记**、且与条款要素不是祖先/后代关系的要素编码。

    C3「限定条件未满足」这条样本要测的正是"诊断解析得出来、但不满足条款"，
    因此诊断必须落在**已登记的另一个要素**上。
    此前样本用的是「未登记的对照病种」—— 那条诊断解析不出任何要素，
    按 R4-B2 / CR-1「没有数据不等于不符合」应判**未判定**而不是「支付范围不符」，
    金标与 PRD 口径不符（R10 前端交付时发现）。

    注意要排除**条款涉及的全部要素**（一条限定条款可能写"心力衰竭、房颤"），
    只排除第一个会挑中同条款的第二个要素 → 样本反而变成"满足"。
    """
    required_set: set[str] = set()
    for code in required:
        required_set.add(code)
        required_set.update(index.ancestors(code))
    for element in index.elements:
        if element.code in required_set:
            continue
        # 该要素的父要素在条款里 → 命中它仍可能满足条款，不算"未满足"
        if set(index.ancestors(element.code)) & required_set:
            continue
        return element.code
    return None


def _element_name(index, code: str) -> str:
    element = index.by_code.get(code)
    return element.name if element is not None else code


def _perturbed_name(index, code: str) -> str:
    """C2 语义扰动：全角数字 + 去掉空格（语义不变，文本不像）。"""
    name = _element_name(index, code)
    return "".join(
        chr(ord(ch) - ord("0") + ord("０")) if ch.isdigit() else ch
        for ch in name
    ).replace(" ", "")


def export_dataset(samples: list[EvalSample], path: str) -> str:
    """把评测集导出成 JSON（可冻结、可分享）。"""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump([s.to_dict() for s in samples], handle, ensure_ascii=False, indent=2)
    return path


def load_dataset(path: str) -> list[EvalSample]:
    """从冻结的 JSON 读回评测集。"""
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return [
        EvalSample(
            sample_id=item["sample_id"], layer=item["layer"], case=item["case"],
            expectation=item["expectation"], tags=tuple(item.get("tags") or ()),
        )
        for item in data
    ]
