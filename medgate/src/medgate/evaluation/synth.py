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
        limit = priced[entry.id]
        line = {
            "line_ref": "L1", "local_code": local_code, "name": entry.generic_name,
            "spec": spec, "price": float(limit), "unit": "片",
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
            samples.append(EvalSample(
                sample_id=_next_id("L2"),
                layer=LAYER_L2,
                case=_case(
                    region, service_date,
                    case_id="EVAL-L2-MISS",
                    lines=[dict(line)],
                    diagnoses=[{"name": "未登记的对照病种"}],
                ),
                expectation={
                    "expect_clue_categories": ["支付范围不符"],
                    "expect_no_clue": False,
                    "expect_blocked": False,
                    "expect_undetermined": False,
                    "note": "限定条件未满足，应出支付范围不符线索",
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
        samples.append(EvalSample(
            sample_id=_next_id("L3"),
            layer=LAYER_L3,
            case=_case(
                region, service_date,
                case_id="EVAL-L3-OVER",
                lines=[dict(line, price=round(float(limit) * 10, 4))],
            ),
            expectation={
                "expect_clue_categories": ["限价不符"],
                "expect_no_clue": False,
                "expect_blocked": False,
                "expect_undetermined": False,
                "note": "单价明显高于支付标准，应出限价不符线索",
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
            "expect_clue_categories": ["目录不符"],
            "expect_no_clue": False,
            "expect_blocked": False,
            "expect_undetermined": False,
            "note": "明细药品不在目录，应出目录不符线索",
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
    samples.append(EvalSample(
        sample_id=_next_id("L5"),
        layer=LAYER_L3,
        case=_case(
            region, service_date,
            case_id="EVAL-C5-CLEAN",
            lines=[{"line_ref": "L1", "local_code": "XY0003", "name": "地高辛片",
                    "spec": "0.25mg", "price": 0.20, "unit": "片"}],
            diagnoses=[{"name": "心力衰竭"}],
        ),
        expectation={
            "expect_clue_categories": [],
            "expect_no_clue": True,
            "expect_blocked": False,
            "expect_undetermined": False,
            "note": "合规样本不应出线索",
        },
        tags=(TAG_C5,),
    ))

    # --- C5 空样本：信息缺失 → 未判定，而不是"没问题" ---
    samples.append(EvalSample(
        sample_id=_next_id("L5"),
        layer=LAYER_L4,
        case=_case(
            region, service_date,
            case_id="EVAL-C5-EMPTY",
            prescriptions=[{"rx_ref": "RX1", "name": "二甲双胍缓释片",
                            "dosage_form": "片剂", "spec": "0.5g",
                            "dose": 500, "dose_unit": "mg", "dose_basis": "daily"}],
            allergies=None,
        ),
        expectation={
            "expect_clue_categories": [],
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
    """目录条目 id → 支付标准限价（只取限价公开且有值的）。"""
    from ..models import PriceStandard
    rows = session.scalars(
        select(PriceStandard).where(PriceStandard.limit_price.isnot(None))
    ).all()
    out: dict[int, Any] = {}
    for row in rows:
        out.setdefault(row.catalog_entry_id, row.limit_price)
    return out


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
