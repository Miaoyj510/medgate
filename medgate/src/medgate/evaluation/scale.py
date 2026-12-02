"""分层评测集扩规模（增量 1.20，PRD 9.9.3 / 14.6 SY-1~SY-4）。

v1 的 `synth.build_evaluation_set` 只按种子目录条目逐条展开：24 条目录 → 14 条
样本，离 PRD 的 1,200 条差两个数量级，且**金标本身有 5 处与实现不符**
（第 8 轮评审已指出评测集不可信）。本模块重建这一层。

**金标怎么来的（这一节是本模块的全部要点）**

金标由**构造意图 + 数据事实 + PRD 规则**三者推出，**不调用判定实现**：

  · **构造意图**：这条样本是故意做成"限价超了""药品不在目录里"的，
    意图本身就是期望；
  · **数据事实**：该品种的说明书有没有黑框警告、是不是院内高警示、
    有没有集采约束——这些是**数据**，不是判定结论；
  · **PRD 规则**：命中即出该类别线索 / 未判定该怎么算。

判定实现本身**不参与出题**。这与 v1 的做法不同：v1 用 `match_elements()`
反推"条款要求哪个要素"再据此写诊断名，被测函数既是出题人又是判卷人，
结构上无法证伪实现（R8-B3）。本模块的要素名**直接从要素词典取名字**，
不经过被测的匹配函数。

至于"构造意图 + 规则"推出的期望与实现是否一致，由 `audit_samples()` 去查：
它把不一致**报出来**（expected vs actual），由人判断是金标错了还是实现错了，
**绝不自动把金标改成实现的结果**（那等于让实现给自己判卷）。

**规模与配额**

配额按 PRD 9.9.3 写死（400/300/250/250）。当前种子目录只有 16 条在册条目、
5 条药品映射、5 份说明书，可用组合远达不到配额——生成器**如实报告缺口**
（造了多少、差多少、差在哪个维度），不拿近重复样本把数字凑满。
真实 2025 版目录接入后（PRD DEP-08），同样的代码按条目数自然放大。

**近重复控制**（PRD 9.9.2 C7）

两级：指纹相同 → 直接丢弃；同一「药品组合 + 规则集合」的不同变体 → 计数并报告
（C7 要求的是"检测并报告"，不是一律删掉）。

**样本可追溯**（PRD 14.6 SY-2）

每条样本带 `provenance`：种子条目 + 变换操作链，可逐条复现。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..codes import (
    CATALOG_CANDIDATE,
    CATALOG_NOT_FOUND,
    CODE_INVALID,
    DRUG_BOXED_WARNING,
    DRUG_CONTRAINDICATION,
    DRUG_DOSE,
    DRUG_HIGH_ALERT,
    DRUG_HOSPITAL_CONSTRAINT,
    DRUG_INDICATION,
    DRUG_INTERACTION,
    INFO_MISSING,
    LIMIT_OVER,
    PROTOCOL_OUT,
    SCOPE_VIOLATION,
)
from ..elements import load_index
from ..models import (
    CatalogAlias,
    CatalogEntry,
    DrugLabel,
    HighAlertDrug,
    HospitalConstraint,
    PriceStandard,
    ScopeElement,
)

# PRD 9.9.3 分层目标规模
LAYER_TARGETS: dict[str, int] = {
    "L1 目录对齐层": 400,
    "L2 支付范围层": 300,
    "L3 编码与费用层": 250,
    "L4 规则与用药层": 250,
}

# 合成步骤标签
TAG_C1 = "C1 骨架生成"
TAG_C2 = "C2 语义扰动"
TAG_C3 = "C3 跨层错配"
TAG_C4 = "C4 版本错配"
TAG_C5 = "C5 负样本"
TAG_C7 = "C7 去重与泄漏检查"



# ============================== 意图 ==============================


@dataclass(frozen=True)
class Intent:
    """一条明细的构造意图：期望的线索类别集合 + 是否应当未判定。

    `categories` 是**期望出现**的类别；`undetermined` 指这条明细所在的
    判定线是否应有未判定项（PRD 的"没有数据不等于没问题"）。
    """

    categories: tuple[str, ...] = ()
    undetermined: bool = False
    description: str = ""


# ---- 费用侧意图 ----
INTENT_CLEAN = Intent(description="目录命中、价格合规、编码有效、限定要素满足")
INTENT_OVER_LIMIT = Intent((LIMIT_OVER,), False, "单价高于支付标准")
# 药品名不在目录。带院内码时还会触发「编码与名称不一致 → 编码不符」
# （明细写了一个目录里没有的名字，而院内码映射到的药品名与之不同），
# 这是**构造的直接后果**，所以期望里必须写上，不是实现的问题。
INTENT_CATALOG_MISS = Intent(
    (CATALOG_NOT_FOUND, CODE_INVALID), True, "明细药品不在目录（带院内码，编码与名称不一致）")
INTENT_CATALOG_MISS_NO_CODE = Intent(
    (CATALOG_NOT_FOUND, INFO_MISSING), True, "明细药品不在目录且缺编码要素")
INTENT_CATALOG_CANDIDATE = Intent((CATALOG_CANDIDATE,), True, "通用名命中但规格未定")
INTENT_CODE_INVALID = Intent((CODE_INVALID,), True, "院内码无生效映射")
INTENT_CODE_AMBIGUOUS = Intent((CODE_INVALID,), True, "院内码映射不唯一")
INTENT_INFO_MISSING = Intent((INFO_MISSING,), True, "既无院内码也无医保编码")
INTENT_PRICE_NOT_PUBLIC = Intent((), True, "目录限价不公开 → 限价不可判定")
INTENT_PRICE_UNIT_MISMATCH = Intent((), True, "计价单位不可比 → 限价不可判定")
INTENT_PROTOCOL_OUT = Intent((PROTOCOL_OUT,), True, "协议期外 → 支付状态不可判定")
INTENT_SCOPE_MISS = Intent((SCOPE_VIOLATION,), False, "限定要素未命中")
INTENT_SCOPE_UNKNOWN = Intent((), True, "限定要素无法解析 → 未判定")

# ---- 用药侧意图 ----
INTENT_RX_CLEAN = Intent(description="说明书可核、剂量合规、无禁忌命中")
INTENT_RX_DOSE_OVER = Intent((DRUG_DOSE,), False, "日剂量超说明书上限")
INTENT_RX_DURATION_OVER = Intent((DRUG_DOSE,), False, "疗程超说明书上限")
INTENT_RX_CONTRA = Intent((DRUG_CONTRAINDICATION,), False, "过敏史命中说明书过敏原")
INTENT_RX_INDICATION = Intent((DRUG_INDICATION,), False, "适应症候选越界（候选线索，非结论）")
INTENT_RX_DDI = Intent((DRUG_INTERACTION,), False, "两药存在 DDI 规则")


# ============================== 种子 ==============================


@dataclass(frozen=True)
class FeeSeed:
    """一颗费用侧种子：目录条目 + 院内码 + 限价 + 要素 + 别名。"""

    entry: CatalogEntry
    local_code: str | None = None
    limit: Any = None
    limit_unit: str = ""
    restriction: str = ""
    element_names: tuple[str, ...] = ()
    element_aliases: tuple[tuple[str, ...], ...] = ()
    aliases: tuple[str, ...] = ()
    price_public: bool = True
    has_protocol: bool = False


@dataclass(frozen=True)
class RxSeed:
    """一颗用药侧种子：说明书 + 过敏原 + 适应症要素 + 院内约束。"""

    label: DrugLabel
    allergen_keywords: tuple[str, ...] = ()
    indication_elements: tuple[str, ...] = ()
    baseline_categories: tuple[str, ...] = ()   # 由数据事实推出的固定线索（黑框/高警示/院内约束）


@dataclass(frozen=True)
class Item:
    """案件里的一条明细（费用明细或处方）及其构造意图。

    `baseline_categories` 是**数据事实**推出的固定线索类别：例如该品种的
    说明书有黑框警告（→ 说明书提示）、在院内高警示清单上（→ 高警示药品）、
    有集采/药事会约束（→ 院内约束）。这些线索**与本次测的维度无关**，
    但只要用了这个药就一定会出现，所以期望里必须算上——
    否则金标就会因为"少算了一条必然出现的线索"而误报实现。
    """

    kind: str                          # "fee" / "rx"
    payload: dict[str, Any]
    intent: Intent
    note: str = ""
    baseline_categories: tuple[str, ...] = ()


@dataclass
class GeneratedSample:
    """一条分层样本。"""

    sample_id: str
    layer: str
    scenario: str
    case: dict[str, Any]
    expectation: dict[str, Any]
    tags: tuple[str, ...] = ()
    provenance: dict[str, Any] = field(default_factory=dict)
    fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "layer": self.layer,
            "scenario": self.scenario,
            "case": self.case,
            "expectation": self.expectation,
            "tags": list(self.tags),
            "provenance": dict(self.provenance),
            "fingerprint": self.fingerprint,
        }

    def to_sample(self):
        """转成 `evaluation.synth.EvalSample`（与 v1 集合同构，可合并评测）。"""
        from .synth import EvalSample

        return EvalSample(
            sample_id=self.sample_id,
            layer=self.layer,
            case=self.case,
            expectation=self.expectation,
            tags=self.tags,
        )


def _fingerprint(layer: str, scenario: str, case: dict[str, Any],
                 expectation: dict[str, Any]) -> str:
    """样本指纹：去掉 case_id 与顺序噪声后的稳定摘要。"""
    payload = {
        "layer": layer,
        "scenario": scenario,
        # 计价单位必须进指纹（R10-S2）："计价单位不可比"正是 L3 的核心场景，
        # 此前指纹不计 unit，单位变体被判完全重复而静默丢弃。
        "lines": sorted(
            (str(line.get("name") or ""), str(line.get("spec") or ""),
             str(line.get("price") or ""), str(line.get("local_code") or ""),
             str(line.get("unit") or ""))
            for line in (case.get("lines") or [])
        ),
        "prescriptions": sorted(
            (str(rx.get("name") or ""), str(rx.get("spec") or ""),
             str(rx.get("dose") or ""), str(rx.get("frequency") or ""),
             str(rx.get("duration_days") or ""), str(rx.get("dose_unit") or ""))
            for rx in (case.get("prescriptions") or [])
        ),
        "diagnoses": sorted(str(d.get("name") or "") for d in (case.get("diagnoses") or [])),
        "expect": sorted(expectation.get("expect_clue_categories") or ()),
        # 期望布尔也要进指纹：只报线索类别不同的两条样本，
        # "应当未判定"与"应当阻断"的差别此前被当成同一条。
        "expect_flags": (
            bool(expectation.get("expect_undetermined")),
            bool(expectation.get("expect_blocked")),
        ),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]



# ============================== 种子采集 ==============================


def _element_names_in_text(text: str, elements: list[ScopeElement]) -> list[str]:
    """条款文本里出现的要素**名字**（不调用被测的 match_elements）。

    这是 R8-B3 的关键修正：金标不再由被测函数反推。

    但也不能用"原始子串包含"来判断——真实条款里有空格
    （"限用于 2 型糖尿病患者"），按原文子串匹配会漏掉"2型糖尿病"，
    只命中父要素"糖尿病"，于是构造出的样本期望与实现对不上
    （实现归一后取的是**更具体**的那个）。

    所以这里用**归一后的文本**做包含判断，并取**最长匹配**的元素名：
    "2 型糖尿病" 归一后含 "2型糖尿病"，比父要素 "糖尿病" 更具体，
    取最长才是条款的真实意图。这与实现的最长匹配口径一致，
    但**推导路径独立**（不调用 match_elements）。
    """
    if not text:
        return []
    from ..elements import norm

    normalized = norm(text)
    if not normalized:
        return []
    # 每个要素取它在条款里**最长**的命中写法（名称或别名）
    forms: dict[str, str] = {}
    for element in elements:
        names = [element.name] + [
            a.strip() for a in (element.aliases or "").split(",") if a.strip()
        ]
        hits = [norm(n) for n in names if n and norm(n) and norm(n) in normalized]
        if hits:
            forms[element.name] = max(hits, key=len)
    if not forms:
        return []

    # **重叠消解**：若 A 的命中写法被 B 的命中写法包含（A 更宽泛），
    # 丢掉 A —— "限用于 2 型糖尿病患者" 里的 "糖尿病" 是 "2型糖尿病" 的
    # 宽泛写法，条款要的是后者。
    #
    # 但**并列的多个要素都要保留**："限用于 心力衰竭、房颤患者"
    # 里的两个要素互不包含，两个都要（实现按"或"的关系处理）。
    kept = []
    for name, form in forms.items():
        if any(
            other is not name and other_form != form and form in other_form
            for other, other_form in forms.items()
        ):
            continue
        kept.append(name)
    return list(dict.fromkeys(kept))


def _aliases_of(session: Session, generic_name: str) -> tuple[str, ...]:
    rows = session.scalars(
        select(CatalogAlias).where(CatalogAlias.generic_name == generic_name)
        .order_by(CatalogAlias.id)
    ).all()
    return tuple(row.alias_name for row in rows if row.alias_name)


def collect_fee_seeds(
    session: Session,
    *,
    catalog_version: str = "NRDL-2025",
    service_date: str = "2026-03-14",
) -> list[FeeSeed]:
    """采集费用侧种子。"""
    from datetime import date as _date

    day = _date.fromisoformat(service_date)
    index = load_index(session, day)
    elements = list(index.elements)

    from .synth import _local_codes, _priced_entries

    local_codes = _local_codes(session)
    priced = _priced_entries(session)
    units = _price_units(session)

    seeds: list[FeeSeed] = []
    entries = session.scalars(
        select(CatalogEntry)
        .where(CatalogEntry.catalog_version == catalog_version,
               CatalogEntry.generic_name.isnot(None),
               CatalogEntry.generic_name != "")
        .order_by(CatalogEntry.id)
    ).all()
    for entry in entries:
        names = _element_names_in_text(entry.restriction_text or "", elements)
        alias_groups: list[tuple[str, ...]] = []
        for name in names:
            element = next((e for e in elements if e.name == name), None)
            if element is None:
                continue
            alias_groups.append(tuple(
                a.strip() for a in (element.aliases or "").split(",") if a.strip()
            ))
        seeds.append(FeeSeed(
            entry=entry,
            local_code=local_codes.get(entry.generic_name),
            limit=priced.get(entry.id),
            limit_unit=units.get(entry.id, ""),
            restriction=entry.restriction_text or "",
            element_names=tuple(names),
            element_aliases=tuple(alias_groups),
            aliases=_aliases_of(session, entry.generic_name),
            price_public=bool(entry.price_public),
            has_protocol=getattr(entry, "protocol", None) is not None,
        ))
    return seeds


def _price_units(session: Session) -> dict[int, str]:
    """目录条目 id → 支付标准的计价单位（限价可比性判定的依据）。"""
    rows = session.scalars(
        select(PriceStandard).where(PriceStandard.limit_price.isnot(None))
    ).all()
    out: dict[int, str] = {}
    for row in rows:
        out.setdefault(row.catalog_entry_id, row.unit or "")
    return out


def collect_rx_seeds(session: Session) -> list[RxSeed]:
    """采集用药侧种子（含由数据事实推出的固定线索基线）。"""
    rows = session.scalars(select(DrugLabel).order_by(DrugLabel.id)).all()
    alerts = session.scalars(select(HighAlertDrug)).all()
    constraints = session.scalars(select(HospitalConstraint)).all()
    out: list[RxSeed] = []
    for label in rows:
        baseline: list[str] = []
        if (label.boxed_warning or "").strip():
            baseline.append(DRUG_BOXED_WARNING)
        if any(
            a.generic_name == label.generic_name
            and (a.dosage_form in ("", None) or a.dosage_form == label.dosage_form)
            and (a.spec in ("", None) or a.spec == label.spec)
            and a.require_boxed_warning
            for a in alerts
        ):
            # 高警示药品会**强制输出黑框警告全文**（PRD FR-DRUG-04）
            baseline.append(DRUG_HIGH_ALERT)
        if any(
            (c.scope or "").strip() == "" or label.generic_name in (
                s.strip() for s in (c.scope or "").replace("，", ",").split(","))
            for c in constraints
        ):
            baseline.append(DRUG_HOSPITAL_CONSTRAINT)
        out.append(RxSeed(
            label=label,
            allergen_keywords=tuple(
                k.strip() for k in (label.allergen_keywords or "").split(",") if k.strip()
            ),
            indication_elements=tuple(
                e.strip() for e in (label.indication_elements or "").split(",") if e.strip()
            ),
            baseline_categories=tuple(dict.fromkeys(baseline)),
        ))
    return out



# ============================== 场景构造 ==============================
#
# 每个构造器产出 (case, expectation, tags, provenance)。
#
# 期望的算法：**并集**
#   · 线索类别 = 所有明细的意图类别 ∪ 所有用药侧种子的数据事实基线
#   · 未判定   = 任一明细的意图要求未判定
#
# 这就是"金标由构造决定"的具体落地：明细各自的意图是设计时写死的，
# 组合案件的期望就是它们的并集。实现怎么判，生成器不关心。


def _case(region: str, service_date: str, case_id: str, **parts: Any) -> dict[str, Any]:
    base = {
        "case_id": case_id,
        "region": region,
        "service_date": service_date,
        "lines": [],
        "prescriptions": [],
        "allergies": ["青霉素"],
        "diagnoses": [],
    }
    base.update(parts)
    return base


def _expect(items: list[Item], *, blocked: bool = False, note: str = "") -> dict[str, Any]:
    categories: list[str] = []
    undetermined = False
    for item in items:
        categories.extend(item.intent.categories)
        categories.extend(item.baseline_categories)
        if item.intent.undetermined:
            undetermined = True
    unique = list(dict.fromkeys(categories))
    return {
        "expect_clue_categories": unique,
        "expect_no_clue": not unique,
        "expect_blocked": blocked,
        "expect_undetermined": undetermined,
        "note": note,
    }


def _line(seed: FeeSeed, name: str, price: Any, unit: str,
          *, local_code: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "line_ref": "L1",
        "name": name,
        "spec": seed.entry.spec or "",
        "price": None if price is None else float(price),
        "unit": unit,
    }
    code = seed.local_code if local_code is None else local_code
    if code:
        payload["local_code"] = code
    return payload


def _rx(seed: RxSeed, *, dose: Any = 1, dose_unit: str = "mg",
        dose_basis: str = "single", frequency: Any = 1,
        duration_days: Any = None, name: str | None = None) -> dict[str, Any]:
    label = seed.label
    payload: dict[str, Any] = {
        "rx_ref": "RX1",
        "name": name or label.generic_name,
        "spec": label.spec or "",
        "dosage_form": label.dosage_form or "",
        "dose": dose,
        "dose_unit": dose_unit,
        "dose_basis": dose_basis,
        "frequency": frequency,
    }
    if duration_days is not None:
        payload["duration_days"] = duration_days
    return payload


def _diagnosis_names(seed: FeeSeed) -> tuple[str, ...]:
    return seed.element_names


def _other_registered_element(session: Session, exclude: tuple[str, ...]) -> str | None:
    """找一个**不属于 exclude** 的已登记要素名（用于构造"限定要素未命中"）。"""
    rows = session.scalars(
        select(ScopeElement).order_by(ScopeElement.code)
    ).all()
    for row in rows:
        if row.name not in exclude:
            return row.name
    return None


# ---------------------------------------------------------------- L1


def build_l1_samples(
    session: Session,
    seeds: list[FeeSeed],
    *,
    region: str,
    service_date: str,
) -> list[GeneratedSample]:
    """L1 目录对齐层：目录存在性 / 限价不可判定 / 调出品种。

    构造的四种意图：
      catalog_miss        药品不在目录 → 目录不符
      catalog_candidate   通用名命中但规格未定 → 目录待确认
      price_not_public    限价不公开 → 受控未判定（HB-2）
      clean               目录精确命中且价格合规 → 无线索
    """
    out: list[GeneratedSample] = []
    counter = 0

    def _next_id() -> str:
        nonlocal counter
        counter += 1
        return f"L1-{counter:04d}"

    for seed in seeds:
        name = seed.entry.generic_name
        # --- 目录外药品 ---
        # 带院内码 → 编码映射到的药品名与明细名不一致 → 编码与名称不一致
        # 无院内码 → 编码要素缺失 → 信息缺失
        # 两种构造的期望不同，故分两个场景。
        fake = f"目录外药品-{name}-{seed.entry.id}"
        if seed.local_code:
            payload = _line(seed, fake, 1.0, seed.limit_unit or "片",
                            local_code=seed.local_code)
            item = Item("fee", payload, INTENT_CATALOG_MISS)
            note = "明细药品不在目录，应出目录不符（编码与名称同时不一致）"
        else:
            payload = _line(seed, fake, 1.0, seed.limit_unit or "片", local_code="")
            payload.pop("local_code", None)
            item = Item("fee", payload, INTENT_CATALOG_MISS_NO_CODE)
            note = "明细药品不在目录且缺编码要素，应出目录不符与信息缺失"
        case = _case(region, service_date, _next_id(), lines=[payload])
        out.append(GeneratedSample(
            sample_id=case["case_id"], layer="L1 目录对齐层",
            scenario="catalog_miss", case=case,
            expectation=_expect([item], note=note),
            tags=(TAG_C1, TAG_C3),
            provenance={"seed": name, "chain": ["目录外药品名"]},
        ))

        # --- 限价不公开 ---
        if not seed.price_public and seed.local_code:
            item = Item("fee", _line(seed, name, None, seed.limit_unit or "片"),
                        INTENT_PRICE_NOT_PUBLIC)
            case = _case(region, service_date, _next_id(), lines=[item.payload])
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L1 目录对齐层",
                scenario="price_not_public", case=case,
                expectation=_expect([item], note="目录限价不公开，限价不可判定（HB-2）"),
                tags=(TAG_C1, TAG_C3),
                provenance={"seed": name, "chain": ["限价不公开条目"]},
            ))

        # --- 目录精确命中且价格合规 ---
        if seed.local_code and seed.limit is not None and not seed.restriction:
            item = Item("fee", _line(seed, name, float(seed.limit), seed.limit_unit or "片"),
                        INTENT_CLEAN)
            case = _case(region, service_date, _next_id(), lines=[item.payload])
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L1 目录对齐层",
                scenario="catalog_hit_clean", case=case,
                expectation=_expect([item], note="目录精确命中且价格合规，不应出线索"),
                tags=(TAG_C1,),
                provenance={"seed": name, "chain": ["通用名", "价格=支付标准"]},
            ))

        # --- 目录候选集：通用名命中、规格给错 ---
        if seed.local_code and seed.limit is not None:
            wrong_spec = "999X"
            payload = _line(seed, name, float(seed.limit), seed.limit_unit or "片")
            payload["spec"] = wrong_spec
            item = Item("fee", payload, INTENT_CATALOG_CANDIDATE)
            case = _case(region, service_date, _next_id(), lines=[item.payload])
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L1 目录对齐层",
                scenario="catalog_candidate", case=case,
                expectation=_expect(
                    [item], note="通用名命中但规格未唯一确定，应出目录待确认（候选集）"),
                tags=(TAG_C1, TAG_C3),
                provenance={"seed": name, "chain": ["规格改错"]},
            ))

    return out



# ---------------------------------------------------------------- L2


def build_l2_samples(
    session: Session,
    seeds: list[FeeSeed],
    *,
    region: str,
    service_date: str,
) -> list[GeneratedSample]:
    """L2 支付范围层：限定要素命中 / 未命中 / 无法解析。

    构造的三种意图：
      scope_hit     病例诊断命中条款要素 → 不出支付范围不符
      scope_miss    病例诊断是**另一个已登记**要素 → 支付范围不符
      scope_unknown 病例诊断解析不到已登记要素 → 未判定（不出结论）
    """
    out: list[GeneratedSample] = []
    counter = 0

    def _next_id() -> str:
        nonlocal counter
        counter += 1
        return f"L2-{counter:04d}"

    for seed in seeds:
        if not seed.element_names or not seed.local_code or seed.limit is None:
            continue
        name = seed.entry.generic_name
        element = seed.element_names[0]
        price = float(seed.limit)
        unit = seed.limit_unit or "片"

        # --- 命中 ---
        item = Item("fee", _line(seed, name, price, unit), INTENT_CLEAN)
        case = _case(region, service_date, _next_id(),
                     lines=[item.payload], diagnoses=[{"name": element}])
        out.append(GeneratedSample(
            sample_id=case["case_id"], layer="L2 支付范围层",
            scenario="scope_hit", case=case,
            expectation=_expect([item], note="限定要素命中，不应出支付范围不符"),
            tags=(TAG_C1,),
            provenance={"seed": name, "chain": [f"诊断={element}"]},
        ))

        # --- 未命中：换一个已登记要素 ---
        other = _other_registered_element(session, tuple(seed.element_names))
        if other:
            item = Item("fee", _line(seed, name, price, unit), INTENT_SCOPE_MISS)
            case = _case(region, service_date, _next_id(),
                         lines=[item.payload], diagnoses=[{"name": other}])
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L2 支付范围层",
                scenario="scope_miss", case=case,
                expectation=_expect([item], note="限定要素未命中，应出支付范围不符"),
                tags=(TAG_C1, TAG_C3),
                provenance={"seed": name, "chain": [f"诊断={other}（非条款要素）"]},
            ))

        # --- 无法解析：诊断不是已登记要素 ---
        item = Item("fee", _line(seed, name, price, unit), INTENT_SCOPE_UNKNOWN)
        case = _case(region, service_date, _next_id(),
                     lines=[item.payload], diagnoses=[{"name": "未登记的对照病种"}])
        out.append(GeneratedSample(
            sample_id=case["case_id"], layer="L2 支付范围层",
            scenario="scope_unknown", case=case,
            expectation=_expect(
                [item], note="病例要素解析不到已登记要素，应判未判定（不出支付范围不符）"),
            tags=(TAG_C1, TAG_C5),
            provenance={"seed": name, "chain": ["诊断=未登记病种"]},
        ))

        # --- 语义扰动：把诊断写成全角 ---
        if seed.element_aliases:
            for alias in seed.element_aliases[0][:2]:
                item = Item("fee", _line(seed, name, price, unit), INTENT_CLEAN)
                case = _case(region, service_date, _next_id(),
                             lines=[item.payload], diagnoses=[{"name": alias}])
                out.append(GeneratedSample(
                    sample_id=case["case_id"], layer="L2 支付范围层",
                    scenario="scope_hit_alias", case=case,
                    expectation=_expect(
                        [item], note="诊断用要素别名书写，语义不变，仍应命中"),
                    tags=(TAG_C1, TAG_C2),
                    provenance={"seed": name, "chain": [f"诊断别名={alias}"]},
                ))

    return out


# ---------------------------------------------------------------- L3


def build_l3_samples(
    session: Session,
    seeds: list[FeeSeed],
    *,
    region: str,
    service_date: str,
) -> list[GeneratedSample]:
    """L3 编码与费用层：编码有效性 / 重复收费语义 / 限价。

    构造的四种意图：
      over_limit       单价高于支付标准 → 限价不符
      code_invalid     院内码无生效映射 → 编码不符
      info_missing     既无院内码也无医保码 → 信息缺失
      clean            目录命中、价格合规、编码有效 → 无线索
    """
    out: list[GeneratedSample] = []
    counter = 0

    def _next_id() -> str:
        nonlocal counter
        counter += 1
        return f"L3-{counter:04d}"

    for seed in seeds:
        name = seed.entry.generic_name
        unit = seed.limit_unit or "片"

        # --- 超限价 ---
        # 有限定条款的种子要把诊断也带上（命中条款要素），
        # 否则支付范围那一线判「未判定」，这条明细就不算"已核完"，
        # 期望里的"未判定=False"就不成立了。
        if seed.local_code and seed.limit is not None:
            payload = _line(seed, name, round(float(seed.limit) * 3, 4), unit)
            diagnoses = ([{"name": seed.element_names[0]}] if seed.element_names else [])
            item = Item("fee", payload, INTENT_OVER_LIMIT)
            case = _case(region, service_date, _next_id(), lines=[payload],
                         diagnoses=diagnoses)
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L3 编码与费用层",
                scenario="price_over_limit", case=case,
                expectation=_expect([item], note="单价高于支付标准，应出限价不符"),
                tags=(TAG_C1,),
                provenance={"seed": name, "chain": ["价格=支付标准×3"]},
            ))

        # --- 院内码无映射 ---
        if seed.local_code and seed.limit is not None:
            payload = _line(seed, name, float(seed.limit), unit,
                            local_code="XY9999")
            diagnoses = ([{"name": seed.element_names[0]}] if seed.element_names else [])
            item = Item("fee", payload, INTENT_CODE_INVALID)
            case = _case(region, service_date, _next_id(), lines=[payload],
                         diagnoses=diagnoses)
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L3 编码与费用层",
                scenario="code_invalid", case=case,
                expectation=_expect([item], note="院内码无生效映射，应出编码不符"),
                tags=(TAG_C1, TAG_C3),
                provenance={"seed": name, "chain": ["local_code=未映射码"]},
            ))

        # --- 既无院内码也无医保码 ---
        if seed.limit is not None:
            payload = _line(seed, name, float(seed.limit), unit, local_code="")
            payload.pop("local_code", None)
            diagnoses = ([{"name": seed.element_names[0]}] if seed.element_names else [])
            item = Item("fee", payload, INTENT_INFO_MISSING)
            case = _case(region, service_date, _next_id(), lines=[payload],
                         diagnoses=diagnoses)
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L3 编码与费用层",
                scenario="info_missing", case=case,
                expectation=_expect([item], note="缺少编码要素，应出信息缺失"),
                tags=(TAG_C1, TAG_C5),
                provenance={"seed": name, "chain": ["去掉院内码与医保码"]},
            ))

        # --- 计价单位不可比 ---
        if seed.local_code and seed.limit is not None:
            payload = _line(seed, name, float(seed.limit), "盒")
            diagnoses = ([{"name": seed.element_names[0]}] if seed.element_names else [])
            item = Item("fee", payload, INTENT_PRICE_UNIT_MISMATCH)
            case = _case(region, service_date, _next_id(), lines=[payload],
                         diagnoses=diagnoses)
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L3 编码与费用层",
                scenario="price_unit_mismatch", case=case,
                expectation=_expect(
                    [item], note="计价单位不可比，限价不可判定（不得误判超限）"),
                tags=(TAG_C1, TAG_C3),
                provenance={"seed": name, "chain": ["计价单位改成盒"]},
            ))

    return out



# ---------------------------------------------------------------- L4


def _rx_unresolved(
    seed: RxSeed,
    *,
    allergies_provided: bool,
    diagnosis_resolves: bool,
) -> bool:
    """按**数据事实**判断这条处方是否会有未判定项（不调用判定实现）。

    判定规则来自 PRD：一条处方"已核完"要求五条判定线都有结论
    （说明书可核 / 禁忌已核 / 剂量已核 / 适应症已核 / 相互作用已核）。

      · 说明书没登记剂量单位，或两个剂量上限都没登记 → 剂量不可比 → 未判定；
      · 没提供过敏史 → 禁忌未判定；
      · 说明书没登记适应症要素 → 适应症未判定；
      · 病例诊断解析不到已登记要素 → 适应症未判定。
    """
    label = seed.label
    if not (label.dose_unit or "").strip():
        return True
    if label.max_dose_per_day is None and label.max_dose_per_single is None:
        return True
    if not allergies_provided:
        return True
    if not seed.indication_elements:
        return True
    if not diagnosis_resolves:
        return True
    return False


def _compliant_dose(seed: RxSeed) -> tuple[Any, str, str, bool]:
    """一个**不超限**的剂量（数值、口径、单位、说明书单位是否登记）。

    构造"只测某一个维度"的样本时，剂量必须合规，
    否则会顺带出「剂量异常」，把这一条样本测的维度搅浑。
    """
    label = seed.label
    unit = label.dose_unit or "mg"
    if label.max_dose_per_day is not None:
        value = float(label.max_dose_per_day) / 2
        return round(value, 4), unit, "daily", True
    if label.max_dose_per_single is not None:
        return round(float(label.max_dose_per_single) / 2, 4), unit, "single", True
    # 没有剂量上限可比：剂量线必然未判定
    return 1, unit, "daily", False


def build_l4_samples(
    session: Session,
    rx_seeds: list[RxSeed],
    fee_seeds: list[FeeSeed],
    *,
    region: str,
    service_date: str,
) -> list[GeneratedSample]:
    """L4 规则与用药层：禁忌 / DDI / 剂量 / 疗程 / 适应症。

    构造的意图：
      dose_over     日剂量超说明书上限 → 剂量异常
      duration_over 疗程超说明书上限 → 剂量异常
      contra        过敏史命中说明书过敏原 → 配伍禁忌
      indication    适应症要素未命中 → 适应症候选越界（候选线索，非结论）
      ddi           两药存在 DDI 规则 → 药物相互作用

    每条样本都只让**一个**维度出问题，其余维度保持合规或明确未判定，
    这样线索类别与构造意图一一对应，不会互相干扰。
    """
    out: list[GeneratedSample] = []
    counter = 0

    def _next_id() -> str:
        nonlocal counter
        counter += 1
        return f"L4-{counter:04d}"

    for seed in rx_seeds:
        label = seed.label
        name = label.generic_name
        unit = label.dose_unit or "mg"
        baseline = seed.baseline_categories
        # 让适应症与禁忌两条线都"已核完"的诊断：命中说明书适应症要素
        hit_diagnosis = seed.indication_elements[0] if seed.indication_elements else None

        # --- 日剂量超上限 ---
        if label.max_dose_per_day is not None:
            over = round(float(label.max_dose_per_day) * 2, 4)
            payload = _rx(seed, dose=over, dose_unit=unit,
                          dose_basis="daily", frequency=1)
            unresolved = _rx_unresolved(
                seed, allergies_provided=True,
                diagnosis_resolves=bool(hit_diagnosis))
            item = Item("rx", payload, INTENT_RX_DOSE_OVER,
                        baseline_categories=baseline)
            case = _case(region, service_date, _next_id(),
                         prescriptions=[payload], allergies=[],
                         diagnoses=[{"name": hit_diagnosis}] if hit_diagnosis else [])
            expectation = _expect([item], note="日剂量超说明书上限，应出剂量异常")
            expectation["expect_undetermined"] = unresolved
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L4 规则与用药层",
                scenario="dose_over", case=case,
                expectation=expectation,
                tags=(TAG_C1,),
                provenance={"seed": name, "chain": [f"日剂量={over}{unit}"]},
            ))

        # --- 疗程超上限 ---
        if label.max_duration_days:
            over_days = int(label.max_duration_days) + 10
            compliant, c_unit, c_basis, _ok = _compliant_dose(seed)
            payload = _rx(seed, dose=compliant, dose_unit=c_unit,
                          dose_basis=c_basis, frequency=1,
                          duration_days=over_days)
            unresolved = _rx_unresolved(
                seed, allergies_provided=True,
                diagnosis_resolves=bool(hit_diagnosis))
            item = Item("rx", payload, INTENT_RX_DURATION_OVER,
                        baseline_categories=baseline)
            case = _case(region, service_date, _next_id(),
                         prescriptions=[payload], allergies=[],
                         diagnoses=[{"name": hit_diagnosis}] if hit_diagnosis else [])
            expectation = _expect([item], note="疗程超说明书上限，应出剂量异常")
            expectation["expect_undetermined"] = unresolved
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L4 规则与用药层",
                scenario="duration_over", case=case,
                expectation=expectation,
                tags=(TAG_C1,),
                provenance={"seed": name, "chain": [f"疗程={over_days}天"]},
            ))

        # --- 配伍禁忌：过敏史命中说明书过敏原 ---
        if seed.allergen_keywords:
            keyword = seed.allergen_keywords[0]
            compliant, c_unit, c_basis, _ok = _compliant_dose(seed)
            payload = _rx(seed, dose=compliant, dose_unit=c_unit,
                          dose_basis=c_basis, frequency=1)
            unresolved = _rx_unresolved(
                seed, allergies_provided=True,
                diagnosis_resolves=bool(hit_diagnosis))
            item = Item("rx", payload, INTENT_RX_CONTRA,
                        baseline_categories=baseline)
            case = _case(region, service_date, _next_id(),
                         prescriptions=[payload], allergies=[keyword],
                         diagnoses=[{"name": hit_diagnosis}] if hit_diagnosis else [])
            expectation = _expect([item], note="过敏史命中说明书过敏原，应出配伍禁忌")
            expectation["expect_undetermined"] = unresolved
            out.append(GeneratedSample(
                sample_id=case["case_id"], layer="L4 规则与用药层",
                scenario="contraindication", case=case,
                expectation=expectation,
                tags=(TAG_C1, TAG_C3),
                provenance={"seed": name, "chain": [f"过敏史={keyword}"]},
            ))

        # --- 适应症候选越界：病例诊断与适应症要素无关 ---
        if seed.indication_elements:
            unrelated = _other_registered_element(session, tuple(seed.indication_elements))
            if unrelated:
                compliant, c_unit, c_basis, _ok = _compliant_dose(seed)
                payload = _rx(seed, dose=compliant, dose_unit=c_unit,
                              dose_basis=c_basis, frequency=1)
                unresolved = _rx_unresolved(
                    seed, allergies_provided=True, diagnosis_resolves=True)
                item = Item("rx", payload, INTENT_RX_INDICATION,
                            baseline_categories=baseline)
                case = _case(region, service_date, _next_id(),
                             prescriptions=[payload], allergies=[],
                             diagnoses=[{"name": unrelated}])
                expectation = _expect(
                    [item], note="适应症要素未命中，应出候选越界线索（非结论）")
                expectation["expect_undetermined"] = unresolved
                out.append(GeneratedSample(
                    sample_id=case["case_id"], layer="L4 规则与用药层",
                    scenario="indication_candidate", case=case,
                    expectation=expectation,
                    tags=(TAG_C1, TAG_C3),
                    provenance={"seed": name, "chain": [f"诊断={unrelated}"]},
                ))

    # --- DDI：两药组合 ---
    pairs = _ddi_pairs(session, rx_seeds)
    for first, second in pairs:
        payloads = []
        diagnoses: list[dict[str, Any]] = []
        unresolved = False
        for index, seed in enumerate((first, second), start=1):
            compliant, c_unit, c_basis, _ok = _compliant_dose(seed)
            payload = _rx(seed, dose=compliant, dose_unit=c_unit,
                          dose_basis=c_basis, frequency=1)
            payload["rx_ref"] = f"RX{index}"
            payloads.append(payload)
            if seed.indication_elements:
                diagnoses.append({"name": seed.indication_elements[0]})
            else:
                unresolved = True
        if first.label.dose_unit is None or second.label.dose_unit is None:
            unresolved = True
        item = Item("rx", payloads[0], INTENT_RX_DDI,
                    baseline_categories=tuple(
                        dict.fromkeys(
                            first.baseline_categories + second.baseline_categories
                        )
                    ))
        case = _case(region, service_date, _next_id(),
                     prescriptions=payloads, allergies=[], diagnoses=diagnoses)
        expectation = _expect([item], note="两药存在 DDI 规则，应出药物相互作用")
        expectation["expect_undetermined"] = unresolved
        out.append(GeneratedSample(
            sample_id=case["case_id"], layer="L4 规则与用药层",
            scenario="ddi_pair", case=case,
            expectation=expectation,
            tags=(TAG_C1, TAG_C3),
            provenance={"seed": f"{first.label.generic_name}+{second.label.generic_name}",
                        "chain": ["两药同用"]},
        ))

    return out


def _ddi_pairs(session: Session, rx_seeds: list[RxSeed]) -> list[tuple[RxSeed, RxSeed]]:
    """从 DDI 规则里取出"两药都有说明书"的药对。

    只有两药**都能归一到说明书**的组合才会产生相互作用线索——
    归一失败的处方不参与配对（R6-S3），所以只取两药都有说明书的规则。
    """
    from ..models import DdiRule

    by_name = {seed.label.generic_name: seed for seed in rx_seeds}
    rows = session.scalars(select(DdiRule).order_by(DdiRule.id)).all()
    out: list[tuple[RxSeed, RxSeed]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        a = by_name.get(row.drug_a)
        b = by_name.get(row.drug_b)
        if a is None or b is None:
            continue
        key = tuple(sorted((a.label.generic_name, b.label.generic_name)))
        if key in seen:
            continue
        seen.add(key)
        out.append((a, b))
    return out


# ---------------------------------------------------------------- 装配


def build_layered_evaluation_set(
    session: Session,
    *,
    region: str = "江西-南昌",
    service_date: str = "2026-03-14",
    catalog_version: str = "NRDL-2025",
    targets: dict[str, int] | None = None,
) -> tuple[list[GeneratedSample], dict[str, Any]]:
    """构造分层评测集。

    返回 (样本列表, 构造报告)。报告里写明每层实际条数、配额与缺口原因。
    """
    targets = dict(targets or LAYER_TARGETS)
    fee_seeds = collect_fee_seeds(
        session, catalog_version=catalog_version, service_date=service_date)
    rx_seeds = collect_rx_seeds(session)

    samples: list[GeneratedSample] = []
    samples.extend(build_l1_samples(
        session, fee_seeds, region=region, service_date=service_date))
    samples.extend(build_l2_samples(
        session, fee_seeds, region=region, service_date=service_date))
    samples.extend(build_l3_samples(
        session, fee_seeds, region=region, service_date=service_date))
    samples.extend(build_l4_samples(
        session, rx_seeds, fee_seeds, region=region, service_date=service_date))

    # --- C7 去重（完全重复丢弃）---
    unique: list[GeneratedSample] = []
    seen: dict[str, str] = {}
    dropped = 0
    for sample in samples:
        sample.fingerprint = _fingerprint(
            sample.layer, sample.scenario, sample.case, sample.expectation)
        if sample.fingerprint in seen:
            dropped += 1
            continue
        seen[sample.fingerprint] = sample.sample_id
        unique.append(sample)

    # --- C7 近重复检测（同一药品组合 + 规则集合）---
    clusters: dict[tuple[str, ...], list[str]] = {}
    for sample in unique:
        key = tuple(sorted(
            [f"fee:{line.get('name')}" for line in (sample.case.get("lines") or [])]
            + [f"rx:{rx.get('name')}" for rx in (sample.case.get("prescriptions") or [])]
        ))
        clusters.setdefault(key, []).append(sample.sample_id)
    near_duplicates = {
        " | ".join(key): ids for key, ids in clusters.items() if len(ids) > 1
    }

    by_layer: dict[str, int] = {}
    for sample in unique:
        by_layer[sample.layer] = by_layer.get(sample.layer, 0) + 1

    gaps = {}
    for layer, target in targets.items():
        actual = by_layer.get(layer, 0)
        if actual < target:
            gaps[layer] = {
                "target": target,
                "actual": actual,
                "shortfall": target - actual,
                "reason": (
                    "种子数据规模不足：当前示例目录只有 %d 条在册条目、%d 条药品映射、"
                    "%d 份说明书，可用组合数达不到配额；接入真实 2025 版目录与编码库后"
                    "同一套代码按条目数自然放大"
                    % (len(fee_seeds),
                       sum(1 for s in fee_seeds if s.local_code),
                       len(rx_seeds))
                ),
            }

    report = {
        "targets": targets,
        "actual_by_layer": by_layer,
        "total": len(unique),
        "dropped_exact_duplicates": dropped,
        "near_duplicate_clusters": len(near_duplicates),
        "near_duplicate_examples": dict(list(near_duplicates.items())[:5]),
        "gaps": gaps,
        "seed_counts": {
            "fee_seeds": len(fee_seeds),
            "fee_seeds_with_local_code": sum(1 for s in fee_seeds if s.local_code),
            "fee_seeds_with_price": sum(1 for s in fee_seeds if s.limit is not None),
            "fee_seeds_with_restriction": sum(1 for s in fee_seeds if s.restriction),
            "rx_seeds": len(rx_seeds),
        },
        "note": (
            "金标由构造意图 + 数据事实推出，不调用判定实现；"
            "实现与金标是否一致由 audit_samples() 报告，不自动改金标"
        ),
    }
    return unique, report

# ============================== 金标与实现的一致性审计 ==============================


def audit_samples(
    session: Session,
    samples: list[GeneratedSample],
    *,
    limit: int = 0,
) -> dict[str, Any]:
    """把构造推出的金标与实现的实际输出逐条比对，**报告**不一致。

    **这个函数绝不改金标**。把金标改成实现的结果，等于让实现给自己判卷，
    评测就失去意义（R8-B3）。这里只做三件事：

      1. 逐条跑实现，比对线索类别；
      2. 把不一致按「可能的原因」分组列出来，供人判断；
      3. 给出不一致率。

    `limit` 大于 0 时只审计前 N 条（快速抽查用）。
    """
    from ..orchestration import run_case

    checked = samples[:limit] if limit else samples
    mismatches: list[dict[str, Any]] = []
    matched = 0
    for sample in checked:
        try:
            result = run_case(dict(sample.case), session=session)
        except Exception as exc:  # noqa: BLE001
            mismatches.append({
                "sample_id": sample.sample_id,
                "layer": sample.layer,
                "scenario": sample.scenario,
                "kind": "execution_error",
                "detail": f"{type(exc).__name__}: {exc}",
            })
            continue
        actual = list(dict.fromkeys(
            clue.get("category") for clue in result.clues if clue.get("category")
        ))
        expected = list(sample.expectation.get("expect_clue_categories") or [])
        # 顺序无关比较
        if sorted(actual) == sorted(expected):
            matched += 1
            continue
        missing = [c for c in expected if c not in actual]
        extra = [c for c in actual if c not in expected]
        mismatches.append({
            "sample_id": sample.sample_id,
            "layer": sample.layer,
            "scenario": sample.scenario,
            "kind": "category_mismatch",
            "expected": expected,
            "actual": actual,
            "missing": missing,
            "unexpected": extra,
            "status": result.status,
            "hint": _mismatch_hint(sample, missing, extra),
        })

    by_scenario: dict[str, int] = {}
    for item in mismatches:
        key = f"{item.get('scenario')}:{item.get('kind')}"
        by_scenario[key] = by_scenario.get(key, 0) + 1

    return {
        "checked": len(checked),
        "matched": matched,
        "mismatch_count": len(mismatches),
        "mismatch_rate": round(len(mismatches) / len(checked), 4) if checked else None,
        "by_scenario": by_scenario,
        "mismatches": mismatches[:50],
        "note": (
            "本审计**不修改金标**：不一致要么是金标写错，要么是实现错了，"
            "由人判断。自动把金标改成实现结果 = 让实现给自己判卷（R8-B3）"
        ),
    }


def _mismatch_hint(sample: GeneratedSample, missing: list[str],
                   extra: list[str]) -> str:
    """给不一致一个**可能原因**的提示（不是结论）。"""
    if "信息缺失" in extra:
        return ("明细缺编码要素时实现会额外出「信息缺失」——"
                "若构造本意是测别的维度，应给明细补上院内码，或把信息缺失写进期望")
    if "限价不符" in extra:
        return ("计价单位与支付标准不一致时实现判「不可比」而非超限；"
                "本样本的计价单位应与价格标准一致")
    if "支付范围不符" in extra:
        return ("限定要素无法解析时实现判「未判定」而非「不符」；"
                "构造「未命中」样本时诊断要用**另一个已登记**要素")
    if "目录不符" in extra:
        return ("药品名不在目录时实现还会因缺编码出「信息缺失」；"
                "若只想测目录维度，需给明细补上可映射的院内码")
    if missing:
        return f"实现未产出期望的线索类别：{'、'.join(missing)}"
    return "实现多产出了线索类别：" + "、".join(extra)
