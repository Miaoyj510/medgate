"""用药安全核查（增量 1.8 / 1.9；第 5 轮评审修订版）。

对应 PRD：
  · FR-DRUG-01 覆盖三类判定：配伍禁忌、药物相互作用（含严重程度与机制）、剂量异常
  · FR-DRUG-02 每条线索给出说明书字段级出处
  · FR-DRUG-03 适应症越界须双向差异说明
  · FR-DRUG-04 高警示品种须显著提示黑框警告
  · FR-DRUG-05 严重程度分级采用数据自带分级 + 管理策略
  · FR-DRUG-06 适应症只能给**候选线索**，结论由药师下

第 5 轮评审指出的根因，这一版逐条改掉：

  R5-B1 配伍禁忌**没有未判定态**。"没有命中"其实是四件事：没有过敏史 /
          说明书没登记过敏原关键词 / 关键词与禁忌文本不一致 / 真的没冲突。
          前三件是数据缺失，不是结论。现在是四态
          （hit / ok / no_allergy_data / no_keywords），后两态不算已核完。
  R5-B2 说明书查找"取第一条"。现在：候选确定（同名同剂型同规格同日命中多版
          → 版本歧义 → 未判定）；规格给不出精确匹配**不再回落**到别的规格；
          未给规格而多规格 → 未判定。
  R5-B3 说明书没有剂型列 → 已加 `dosage_form` 并纳入唯一键。
  R5-B4 剂量语义未定义。现在处方显式带 `dose_basis`（single / daily）与
          `frequency`，缺 `dose_basis` 判未判定（不猜）；单次 × 频次 = 日总量。
  R5-B5 闸门二不走名称归一 → 现在先用别名表把院内名/商品名归一到通用名
          （PRD 9.4 允许跨闸门交换"药品成分标识"，不传语义）。
  R5-Q2 单位别名归一（MG / 毫克 → mg）归到零风险那一侧；真正的换算
          （g ↔ mg、支 ↔ 盒）仍然拒绝，判未判定。
  R5-Q5 覆盖率口径改成"**参与判定的判定线都有结论**"，并给出每条判定线的矩阵。
  R5-S1 补 `governance_backlog`（说明书缺失 / 版本歧义 / 规格未覆盖 /
          名称归一不唯一 / 单位不可比 / 适应症要素未登记）。
  R5-S2 线索分组：违规 / 提示 / 候选分开计数，"有线索处方数"不再被
          黑框警告这类提示稀释。
  R5-S3 每张处方有 `rx_ref`，线索带主体键，跨闸门可对齐。
  R5-Q1 说明书缺失是**数据缺口**，只进治理待办与覆盖率原因，不进临床线索。

纪律：
  · **说明书缺失 = 未判定**，不是"没发现问题"；
  · **适应症越界只出候选线索**，不判定成立；
  · 黑框警告是**提示**，不是违规结论；
  · 单位不可比 / 口径不明 = 未判定，不猜。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.query import resolve_alias
from ..catalog.version import VersionKey, assert_resolved, canonical_region_codes
from ..common.time import valid_at
from ..codes import (
    DRUG_BOXED_WARNING,
    DRUG_CONTRAINDICATION,
    DRUG_DOSE,
    DRUG_HIGH_ALERT,
    DRUG_HOSPITAL_CONSTRAINT,
    DRUG_INDICATION,
    GROUP_ADVISORY,
    GROUP_CANDIDATE,
    GROUP_VIOLATION,
    GOV_ELEMENT_UNREGISTERED,
    GOV_KEYWORDS_MISSING,
    GOV_LABEL_AMBIGUOUS,
    GOV_LABEL_MISSING,
    GOV_LABEL_SPEC,
    GOV_NAME_AMBIGUOUS,
    GOV_UNIT_INCOMPARABLE,
    RULE_BOXED_WARNING,
    RULE_CONTRAINDICATION,
    RULE_DOSE,
    RULE_HIGH_ALERT,
    RULE_HOSPITAL,
    RULE_INDICATION,
    SUBJECT_PRESCRIPTION,
)
from ..elements import (
    ElementIndex,
    case_elements,
    contradicted_required,
    load_index,
    match_elements,
    split_terms,
)
from ..rules.resolver import bind_clues
from ..models import DrugLabel
from .ddi import evaluate_ddi
from .policy import (
    high_alert_drugs,
    hospital_constraints,
    indication_entries,
)
from .units import units_comparable

# ---- 判定线状态 ----
LABEL_OK = "ok"
LABEL_MISSING = "missing"
LABEL_NAME_UNRESOLVED = "name_unresolved"
LABEL_FORM_AMBIGUOUS = "form_ambiguous"
LABEL_SPEC_UNMATCHED = "spec_unmatched"
LABEL_VERSION_AMBIGUOUS = "version_ambiguous"

CONTRA_HIT = "hit"
CONTRA_OK = "ok"
CONTRA_NO_ALLERGY_DATA = "no_allergy_data"
CONTRA_NO_KEYWORDS = "no_keywords"
CONTRA_KEYWORD_INCONSISTENT = "keyword_inconsistent"   # R6-S2：字段自相矛盾

DOSE_OK = "ok"
DOSE_OVER = "over"
DOSE_UNKNOWN = "unknown"

IND_MATCHED = "matched"
IND_CANDIDATE = "candidate"
IND_UNKNOWN = "unknown"

DOSE_BASIS_DAILY = "daily"
DOSE_BASIS_SINGLE = "single"

CHECK_LINES = ("label", "contraindication", "dose", "indication", "interaction")

_SENTENCE_SPLIT = re.compile(r"[。；;\n]+")


@dataclass(frozen=True)
class LabelLookup:
    """说明书查找结果。"""

    state: str
    label: DrugLabel | None = None
    generic_name: str | None = None
    dosage_form: str | None = None
    spec: str | None = None
    reason: str | None = None
    governance: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class DrugReviewResult:
    """用药侧核查结果。"""

    prescriptions: tuple[dict[str, Any], ...] = ()
    clues: tuple[dict[str, Any], ...] = ()
    coverage: dict[str, Any] = field(default_factory=dict)
    governance_backlog: tuple[dict[str, Any], ...] = ()
    ddi: dict[str, Any] = field(default_factory=dict)
    # 台账接线摘要（R10-B1）
    rule_binding: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "prescriptions": list(self.prescriptions),
            "clues": list(self.clues),
            "coverage": self.coverage,
            "governance_backlog": list(self.governance_backlog),
            "ddi": self.ddi,
            "rule_binding": dict(self.rule_binding),
        }


def _to_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None


def _quote(text: str | None, keywords: tuple[str, ...], fallback: int = 200) -> str:
    """按关键词定位句子截取原文片段（R5-S4）。

    此前一律 `text[:200]`，"每日最大剂量"这句话是否落在前 200 字里全凭运气。
    """
    if not text:
        return ""
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]
    for sentence in sentences:
        if any(keyword in sentence for keyword in keywords):
            return sentence[:300]
    return text[:fallback]


def _gov(category: str, subject: str, reason: str, hint: str, **extra: Any) -> dict[str, Any]:
    item = {"category": category, "subject": subject, "reason": reason, "hint": hint}
    item.update(extra)
    return item


def lookup_label(
    session: Session,
    name: str,
    spec: str | None,
    dosage_form: str | None,
    day,
) -> LabelLookup:
    """查找生效中的说明书（确定性选取，不静默取第一条）。"""
    name = (name or "").strip()
    if not name:
        return LabelLookup(state=LABEL_MISSING, reason="处方未提供药品名称")

    generic = name
    form = (dosage_form or "").strip() or None
    eff_spec = (spec or "").strip() or None

    direct = session.scalars(
        select(DrugLabel).where(DrugLabel.generic_name == name)
    ).all()
    if not direct:
        # 名称归一（R5-B5）：院内名/商品名 → 通用名 + 剂型 + 规格
        alias_name, alias_form, alias_spec, alias_rows = resolve_alias(session, name)
        if alias_rows and alias_name is None:
            return LabelLookup(
                state=LABEL_NAME_UNRESOLVED,
                reason=f"名称「{name}」可归一到多个药品，需人工确认",
                governance=(_gov(
                    GOV_NAME_AMBIGUOUS, name,
                    f"名称「{name}」命中 {len(alias_rows)} 条别名，无法唯一归一",
                    "在别名表中指定唯一主用别名，或补录该药名的别名",
                ),),
            )
        if alias_name:
            generic = alias_name
            form = form or (alias_form or None)
            eff_spec = eff_spec or (alias_spec or None)

    candidates = [
        row for row in session.scalars(
            select(DrugLabel).where(DrugLabel.generic_name == generic)
        ).all()
        if valid_at(day, row.effective_from, row.effective_to)
    ]
    if not candidates:
        return LabelLookup(
            state=LABEL_MISSING, generic_name=generic,
            reason=f"未找到「{generic}」在 {day.isoformat()} 生效的说明书",
            governance=(_gov(
                GOV_LABEL_MISSING, generic,
                f"说明书库中「{generic}」在 {day.isoformat()} 没有生效记录",
                "补录该品种说明书（需含剂型、规格、版本与生效期）",
            ),),
        )

    if form:
        by_form = [row for row in candidates if row.dosage_form == form]
        if not by_form:
            return LabelLookup(
                state=LABEL_MISSING, generic_name=generic, dosage_form=form,
                reason=f"未找到剂型为「{form}」的生效说明书",
                governance=(_gov(
                    GOV_LABEL_MISSING, f"{generic}/{form}",
                    f"说明书库中「{generic}」没有剂型「{form}」的生效记录",
                    "补录该剂型的说明书，或核对处方剂型",
                ),),
            )
        candidates = by_form
    else:
        forms = {row.dosage_form for row in candidates}
        if len(forms) > 1:
            return LabelLookup(
                state=LABEL_FORM_AMBIGUOUS, generic_name=generic,
                reason=f"「{generic}」存在多个剂型的说明书（{'/'.join(sorted(forms))}），"
                       "处方未给剂型，无法确定适用说明书",
                governance=(_gov(
                    GOV_NAME_AMBIGUOUS, generic,
                    f"「{generic}」存在多个剂型的说明书，处方未给剂型",
                    "在处方中补齐剂型",
                ),),
            )

    if eff_spec:
        by_spec = [row for row in candidates if row.spec == eff_spec]
        if not by_spec:
            available = sorted({row.spec for row in candidates})
            return LabelLookup(
                state=LABEL_SPEC_UNMATCHED, generic_name=generic,
                dosage_form=form or candidates[0].dosage_form, spec=eff_spec,
                reason=f"说明书规格「{eff_spec}」未登记（该品种现有规格：{'/'.join(available)}）",
                governance=(_gov(
                    GOV_LABEL_SPEC, f"{generic}/{eff_spec}",
                    f"处方规格「{eff_spec}」在说明书中不存在",
                    "核对处方规格；确需该规格请补录对应说明书",
                ),),
            )
        candidates = by_spec
    else:
        specs = {row.spec for row in candidates}
        if len(specs) > 1:
            return LabelLookup(
                state=LABEL_SPEC_UNMATCHED, generic_name=generic,
                dosage_form=form or candidates[0].dosage_form,
                reason=f"处方未给规格，且「{generic}」存在多个规格的说明书"
                       f"（{'/'.join(sorted(specs))}），无法确定适用说明书",
                governance=(_gov(
                    GOV_LABEL_SPEC, generic,
                    f"「{generic}」存在多个规格的说明书，处方未给规格",
                    "在处方中补齐规格",
                ),),
            )

    if len(candidates) > 1:
        versions = sorted(row.version for row in candidates)
        return LabelLookup(
            state=LABEL_VERSION_AMBIGUOUS, generic_name=generic,
            dosage_form=candidates[0].dosage_form, spec=candidates[0].spec,
            reason=f"同一日命中多个说明书版本（{'/'.join(versions)}），无法确定适用版本",
            governance=(_gov(
                GOV_LABEL_AMBIGUOUS, generic,
                f"「{generic}」在 {day.isoformat()} 有 {len(candidates)} 个生效版本",
                "修正说明书生效区间，避免区间重叠",
            ),),
        )

    label = candidates[0]
    return LabelLookup(
        state=LABEL_OK, label=label, generic_name=generic,
        dosage_form=label.dosage_form, spec=label.spec,
    )


def _case_icd_codes(
    session: Session, diagnoses: list[dict[str, Any]], day: date
) -> set[str]:
    """病例诊断对应的 ICD 码（按映射表的生效区间过滤）。"""
    from ..models import DiagnosisMapping

    codes: set[str] = set()
    for item in diagnoses or []:
        local_code = str(item.get("local_code") or "").strip()
        icd_code = str(item.get("icd_code") or "").strip()
        if icd_code:
            codes.add(icd_code)
        if not local_code:
            continue
        for row in session.scalars(
            select(DiagnosisMapping).where(
                DiagnosisMapping.local_code == local_code
            )
        ).all():
            if row.effective_from <= day and (
                row.effective_to is None or row.effective_to >= day
            ) and row.icd_code:
                codes.add(row.icd_code)
    return codes


def evaluate_prescription(
    session: Session,
    prescription: dict[str, Any],
    version_key: VersionKey,
    *,
    allergies: list[str] | None = None,
    diagnoses: list[dict[str, Any]] | None = None,
    index: ElementIndex | None = None,
    rx_ref: str | None = None,
) -> dict[str, Any]:
    """核查单张处方：禁忌 / 剂量 / 黑框警告 / 适应症候选 / 说明书缺失。"""
    day = version_key.service_date
    triple = version_key.version_triple
    # allergies is None = **未提供过敏史**；[] = **已登记"无过敏史"**（R6-S1）
    allergy_items = allergies if allergies is not None else []
    allergies_provided = allergies is not None
    diagnoses = diagnoses or []

    name = str(prescription.get("name") or "").strip()
    spec = str(prescription.get("spec") or "").strip() or None
    dosage_form = str(prescription.get("dosage_form") or "").strip() or None
    dose = _to_decimal(prescription.get("dose"))
    dose_unit = str(prescription.get("dose_unit") or "").strip() or None
    dose_basis = str(prescription.get("dose_basis") or "").strip().lower() or None
    frequency = _to_decimal(prescription.get("frequency"))

    clues: list[dict[str, Any]] = []
    reasons: list[str] = []
    governance: list[dict[str, Any]] = []
    states: dict[str, str] = {}

    lookup = lookup_label(session, name, spec, dosage_form, day)
    states["label"] = lookup.state
    if lookup.state != LABEL_OK:
        if lookup.reason:
            reasons.append(lookup.reason)
        governance.extend(lookup.governance)
        return {
            "rx_ref": rx_ref,
            "name": name,
            "spec": spec,
            "dosage_form": dosage_form,
            "generic_name": lookup.generic_name,
            "dose": str(dose) if dose is not None else None,
            "dose_unit": dose_unit,
            "dose_basis": dose_basis,
            "label_version": None,
            "states": states,
            "clues": clues,
            "undetermined_reasons": reasons,
            "governance": governance,
            "covered": False,
            "check_matrix": {
                "label": False,
                "contraindication": False,
                "dose": False,
                "indication": False,
                "interaction": False,
            },
        }
    label = lookup.label
    assert label is not None

    # --- 配伍禁忌：四态（R5-B1）---
    keywords = split_terms(label.allergen_keywords)
    contra_text = label.contraindication_text or ""
    if not allergies_provided:
        states["contraindication"] = CONTRA_NO_ALLERGY_DATA
        reasons.append("未提供过敏史，配伍禁忌未判定（没有数据不等于无禁忌）")
    elif not keywords:
        states["contraindication"] = CONTRA_NO_KEYWORDS
        reasons.append("说明书未登记过敏原关键词，配伍禁忌未判定")
        governance.append(_gov(
            GOV_KEYWORDS_MISSING, lookup.generic_name or name,
            f"说明书 {label.version} 的过敏原关键词列为空，无法做配伍禁忌判定",
            "补录该品种的过敏原关键词",
        ))
    else:
        hit_allergens = [kw for kw in keywords if any(kw in a for a in allergy_items)]
        if hit_allergens:
            in_text = [kw for kw in hit_allergens if kw in contra_text]
            if not in_text:
                # R6-S2：说明书字段自相矛盾 → 未判定，不替它圆场
                states["contraindication"] = CONTRA_KEYWORD_INCONSISTENT
                reasons.append(
                    "过敏原关键词与禁忌原文不一致，配伍禁忌未判定（说明书字段自相矛盾）"
                )
                governance.append(_gov(
                    GOV_KEYWORDS_MISSING, lookup.generic_name or name,
                    f"过敏原关键词 {'/'.join(hit_allergens)} 未出现在禁忌原文中，"
                    "说明书字段之间不自洽",
                    "核对说明书关键词与禁忌原文",
                ))
            else:
                states["contraindication"] = CONTRA_HIT
                clues.append({
                    "category": DRUG_CONTRAINDICATION,
                    "rule_code": RULE_CONTRAINDICATION,
                    "group": GROUP_VIOLATION,
                    "subject_type": SUBJECT_PRESCRIPTION,
                    "subject_ref": rx_ref,
                    "quote": _quote(contra_text, ("禁用于", "禁用", "不得")) or contra_text[:200],
                    "source_ref": f"drug_label.contraindications（说明书 {label.version}）",
                    "version_triple": triple,
                    "confidence": 0.9,
                    "undetermined_reason": None,
                    "detail": {
                        "name": name,
                        "generic_name": lookup.generic_name,
                        "spec": lookup.spec,
                        "dosage_form": lookup.dosage_form,
                        "allergens": hit_allergens,
                        "label_version": label.version,
                        "field": "contraindications",
                    },
                })
        else:
            states["contraindication"] = CONTRA_OK

    # --- 剂量异常：口径必须明确、单位必须可比（R5-B4 / R5-Q2）---
    states["dose"] = DOSE_UNKNOWN

    # 疗程维度**独立判定**（FR-DRUG-01：剂量异常含超剂量/频次/疗程）。
    #
    # 此前疗程检查被塞在"剂量单位可比"的 else 分支里，于是：
    # 剂量单位缺失或不可比时，**疗程超限整条线索一起消失**——
    # 而疗程是独立维度（天数 vs 天数），根本不需要剂量单位可比。
    # 探针实证：注射用重组人干扰素（说明书未登记剂量上限与单位，只登记疗程上限）
    # 处方疗程 190 天 > 上限 180 天，判出的是「剂量单位缺失，未判定」，
    # 疗程超限这条**违规线索被吞掉**——违规线索被降级逻辑吃掉，是最坏的一类缺陷。
    duration_days = prescription.get("duration_days")
    if duration_days is not None and label.max_duration_days is not None:
        try:
            duration_value = int(duration_days)
        except (TypeError, ValueError):
            duration_value = None
        if duration_value is not None and duration_value > label.max_duration_days:
            states["duration"] = "over"
            clues.append({
                "category": DRUG_DOSE,
                "rule_code": RULE_DOSE,
                "group": GROUP_VIOLATION,
                "subject_type": SUBJECT_PRESCRIPTION,
                "subject_ref": rx_ref,
                "quote": _quote(
                    label.dosage_text, ("疗程", "不超过", "日", "周")) or "",
                "source_ref": f"drug_label.dosage_and_administration（说明书 {label.version}）",
                "version_triple": triple,
                "confidence": 0.9,
                "undetermined_reason": None,
                "detail": {
                    "name": name,
                    "generic_name": lookup.generic_name,
                    "dose_dimension": "duration",
                    "duration_days": duration_value,
                    "max_duration_days": label.max_duration_days,
                    "label_version": label.version,
                    "field": "dosage_and_administration",
                },
            })

    if dose is None:
        reasons.append("处方缺少剂量，剂量未判定")
    elif dose_basis not in (DOSE_BASIS_DAILY, DOSE_BASIS_SINGLE):
        reasons.append("处方未标注剂量口径（single 单次 / daily 日总量），剂量未判定（不猜）")
    elif not dose_unit or not label.dose_unit:
        reasons.append("剂量单位缺失，无法比较，剂量未判定")
    elif not units_comparable(dose_unit, label.dose_unit):
        reasons.append(
            f"剂量单位不可比（处方 {dose_unit}，说明书 {label.dose_unit}），剂量未判定"
        )
        governance.append(_gov(
            GOV_UNIT_INCOMPARABLE, f"{lookup.generic_name}/{lookup.spec}",
            f"处方单位「{dose_unit}」与说明书单位「{label.dose_unit}」不可比",
            "统一为同一单位口径（别名可自动归一；换算需临床药师定规则）",
        ))
    else:
        std_unit = label.dose_unit or ""
        compare_value: Decimal | None = None
        limit: Decimal | None = None
        compare_basis = ""
        if dose_basis == DOSE_BASIS_DAILY:
            compare_value = dose
            limit = label.max_dose_per_day
            compare_basis = "日总量"
        else:
            daily_total = dose * frequency if frequency else None
            if daily_total is not None and label.max_dose_per_day is not None:
                compare_value = daily_total
                limit = label.max_dose_per_day
                compare_basis = f"单次 {dose}{std_unit} × {frequency} 次/日 = 日总量"
            elif label.max_dose_per_single is not None:
                compare_value = dose
                limit = label.max_dose_per_single
                compare_basis = "单次剂量"
            else:
                reasons.append(
                    "处方为单次剂量，但说明书未登记单次最大剂量、处方也未给频次，无法换算日总量"
                )
        if compare_value is not None and limit is not None:
            if compare_value > limit:
                states["dose"] = DOSE_OVER
                clues.append({
                    "category": DRUG_DOSE,
                    "rule_code": RULE_DOSE,
                    "group": GROUP_VIOLATION,
                    "subject_type": SUBJECT_PRESCRIPTION,
                    "subject_ref": rx_ref,
                    "quote": _quote(
                        label.dosage_text,
                        ("每日最大", "最大", "不超过", "不得", "一日", "次"),
                    ) or (label.dosage_text or "")[:200],
                    "source_ref": (
                        f"drug_label.dosage_and_administration（说明书 {label.version}）"
                    ),
                    "version_triple": triple,
                    "confidence": 0.95,
                    "undetermined_reason": None,
                    "detail": {
                        "name": name,
                        "generic_name": lookup.generic_name,
                        "spec": lookup.spec,
                        "dosage_form": lookup.dosage_form,
                        "dose": str(dose),
                        "dose_unit": dose_unit,
                        "dose_basis": dose_basis,
                        "frequency": str(frequency) if frequency else None,
                        "compare_basis": compare_basis,
                        "compare_value": str(compare_value),
                        "limit": str(limit),
                        "label_version": label.version,
                        "field": "dosage_and_administration",
                    },
                })
            else:
                states["dose"] = DOSE_OK
        elif compare_value is None and limit is None:
            if dose_basis == DOSE_BASIS_DAILY:
                reasons.append("说明书未登记每日最大剂量，剂量未判定")
            else:
                reasons.append("说明书未登记单次最大剂量，剂量未判定")

    # --- 高警示药品清单（FR-DRUG-04）：命中即强制输出黑框警告全文 ---
    alerts = high_alert_drugs(session, lookup.generic_name, day)
    for alert in alerts:
        if not alert.require_boxed_warning:
            continue
        states["high_alert"] = "hit"
        clues.append({
            "category": DRUG_HIGH_ALERT,
            "rule_code": RULE_HIGH_ALERT,
            "group": GROUP_ADVISORY,
            "subject_type": SUBJECT_PRESCRIPTION,
            "subject_ref": rx_ref,
            # 强制输出**全文**（不是截窗）：高警示提示被截断就失去了意义
            "quote": label.boxed_warning or (
                "该品种列入院内高警示药品清单，但说明书未登记黑框警告原文，需人工核对"
                f"（来源 {alert.source_ref or '未标注'}，版本 {alert.version or '未标注'}）"
            ),
            "source_ref": f"high_alert_drug（{alert.source_ref or '院内清单'}，"
                          f"版本 {alert.version or '未标注'}）",
            "version_triple": triple,
            "confidence": 0.85,
            "undetermined_reason": None,
            "detail": {
                "name": name,
                "generic_name": lookup.generic_name,
                "has_boxed_warning": bool(label.boxed_warning),
                "list_source": alert.source_ref,
                "list_version": alert.version,
                "field": "boxed_warning",
            },
        })

    # --- 院内约束层（FR-DRUG-07）：药事会制度 / 专科路径 / 集采目录 ---
    for constraint in hospital_constraints(session, lookup.generic_name, day):
        states.setdefault("hospital_constraint", "hit")
        clues.append({
            "category": DRUG_HOSPITAL_CONSTRAINT,
            "rule_code": RULE_HOSPITAL,
            "group": GROUP_ADVISORY,
            "subject_type": SUBJECT_PRESCRIPTION,
            "subject_ref": rx_ref,
            "quote": (constraint.content or constraint.title or "")[:300],
            "source_ref": f"hospital_constraint（{constraint.source_ref or '院内'}，"
                          f"版本 {constraint.version or '未标注'}）",
            "version_triple": triple,
            "confidence": 0.8,
            "undetermined_reason": None,
            "detail": {
                "name": name,
                "generic_name": lookup.generic_name,
                "kind": constraint.kind,
                "title": constraint.title,
                "content": constraint.content,
                "source_ref": constraint.source_ref,
                "version": constraint.version,
                "region_code": constraint.region_code,
                "field": "hospital_constraint",
            },
        })

    # --- 黑框警告：提示，不是违规结论 ---
    if label.boxed_warning:
        states["boxed_warning"] = "warn"
        clues.append({
            "category": DRUG_BOXED_WARNING,
            "rule_code": RULE_BOXED_WARNING,
            "group": GROUP_ADVISORY,
            "subject_type": SUBJECT_PRESCRIPTION,
            "subject_ref": rx_ref,
            "quote": _quote(label.boxed_warning, ("警告", "警示", "黑框")) or label.boxed_warning[:200],
            "source_ref": f"drug_label.boxed_warning（说明书 {label.version}）",
            "version_triple": triple,
            "confidence": 0.8,
            "undetermined_reason": None,
            "detail": {
                "name": name,
                "generic_name": lookup.generic_name,
                "spec": lookup.spec,
                "dosage_form": lookup.dosage_form,
                "label_version": label.version,
                "field": "boxed_warning",
            },
        })

    # --- 适应症候选越界：只出候选线索 ---
    indication_elements = split_terms(label.indication_elements)
    if not indication_elements:
        states["indication"] = IND_UNKNOWN
        reasons.append("说明书未登记适应症要素，适应症未判定")
        governance.append(_gov(
            GOV_ELEMENT_UNREGISTERED, lookup.generic_name or name,
            f"说明书 {label.version} 未登记适应症要素，无法做适应症比对",
            "补录该品种的适应症要素（须在要素词典中已登记）",
        ))
    else:
        idx = index if index is not None else load_index(session, day)
        required = match_elements("、".join(indication_elements), list(idx.elements))
        if not required:
            states["indication"] = IND_UNKNOWN
            reasons.append("适应症要素未登记进要素词典，适应症未判定")
            governance.append(_gov(
                GOV_ELEMENT_UNREGISTERED, lookup.generic_name or name,
                f"适应症要素 {'/'.join(indication_elements)} 不在要素词典中",
                "在要素词典中补录该适应症要素",
            ))
        else:
            case = case_elements(session, diagnoses, day, index=idx)
            broken = {g.get("code") for g in idx.governance}
            if (broken & (set(case.codes) | {el.code for el in required})):
                # R5-B6 残留：父要素链断裂时祖先闭包不可信 → 未判定
                states["indication"] = IND_UNKNOWN
                reasons.append("要素词典父子关系不完整，适应症未判定")
                governance.extend(idx.governance)
            elif case.ambiguous or not case.resolvable:
                states["indication"] = IND_UNKNOWN
                reasons.append("病例诊断要素无法解析，适应症未判定")
            else:
                required_codes = {el.code for el in required}
                coarser = [
                    el for el in required
                    if el.code not in case.direct_codes
                    and set(idx.ancestors(el.code)) & set(case.direct_codes)
                ]
                hit = required_codes & set(case.codes)
                # 疑似表述只影响**与本药适应症相关**的要素（R11-Z-4）：
                # 用药侧此前完全不看 uncertain，两闸对同一不确定性处置相反。
                relevant_suspected = sorted(set(case.suspected_codes) & required_codes)
                # 矛盾记载 = 同一要素既被确认又被明确否认（R12-Z-3''）：
                # 费用侧同一形状判"确定不符"，用药侧此前判"确定命中"——
                # 两闸对同一份病历结论相反。CR-1「不确定取更不出结论的一侧」
                # → 两闸都判未判定，进人工。
                contradicted = contradicted_required(idx, case, required_codes)
                if contradicted:
                    states["indication"] = IND_UNKNOWN
                    reasons.append(
                        "适应症要素存在确认与否定并存的矛盾记载（"
                        + "、".join(contradicted)
                        + "），未判定（需药师确认）")
                elif relevant_suspected:
                    states["indication"] = IND_UNKNOWN
                    reasons.append(
                        "适应症要素存在疑似/待排表述（"
                        + "、".join(relevant_suspected)
                        + "），未判定（需药师确认）")
                elif coarser and not hit:
                    # 病例诊断比说明书适应症更粗 → 粒度不足，未判定（R6-Q4②）
                    states["indication"] = IND_UNKNOWN
                    reasons.append("病例诊断粒度不足以判断适应症相关性，未判定")
                elif hit:
                    states["indication"] = IND_MATCHED
                else:
                    states["indication"] = IND_CANDIDATE
                    # 双向差异说明（FR-DRUG-03）：
                    # 正向 = 药的适应症要素是否覆盖病例；
                    # 反向 = 病例的 ICD 码是否登记在本品的适应症字典里。
                    case_icd = _case_icd_codes(session, diagnoses, day)
                    catalog_icd: set[str] = set()
                    catalog_elements: set[str] = set()
                    for entry in indication_entries(session, lookup.generic_name, day):
                        catalog_icd |= {
                            c.strip() for c in (entry.icd_codes or "")
                            .replace("，", ",").split(",") if c.strip()
                        }
                        catalog_elements |= {
                            e.strip() for e in (entry.indication_elements or "")
                            .replace("，", ",").split(",") if e.strip()
                        }
                    reverse_missing = sorted(case_icd - catalog_icd) if catalog_icd else []
                    clues.append({
                        "category": DRUG_INDICATION,
                        "rule_code": RULE_INDICATION,
                        "group": GROUP_CANDIDATE,
                        "subject_type": SUBJECT_PRESCRIPTION,
                        "subject_ref": rx_ref,
                        "quote": _quote(label.indication_text, ("用于", "适应症")) or (label.indication_text or "")[:200],
                        "source_ref": (
                            f"drug_label.indications_and_usage（说明书 {label.version}）"
                        ),
                        "version_triple": triple,
                        "confidence": 0.5,
                        "undetermined_reason": "适应症相关性需人工判定（候选线索，不作结论）",
                        "detail": {
                            "name": name,
                            "generic_name": lookup.generic_name,
                            "spec": lookup.spec,
                            "dosage_form": lookup.dosage_form,
                            "required_elements": sorted(required_codes),
                            "required_names": [el.name for el in required],
                            "case_elements": sorted(case.codes),
                            "diagnosis_mapping": list(case.details),
                            "case_icd_codes": sorted(case_icd),
                            "drug_indication_icd_codes": sorted(catalog_icd),
                            # 双向差异：药品侧缺的（病例诊断没被覆盖）与病例侧缺的（诊断未登记进本品字典）
                            "bidirectional_diff": {
                                "drug_side_missing": sorted(
                                    set(case.direct_codes) - {el.code for el in required}),
                                "case_side_missing": reverse_missing,
                            },
                            "label_version": label.version,
                            "field": "indications_and_usage",
                        },
                    })

    determined = {
        "label": states.get("label") == LABEL_OK,
        "contraindication": states.get("contraindication") in (CONTRA_HIT, CONTRA_OK),
        "dose": states.get("dose") in (DOSE_OK, DOSE_OVER),
        "indication": states.get("indication") in (IND_MATCHED, IND_CANDIDATE),
        # interaction 在批级判定后回填（药对是案件级概念）
        "interaction": True,
    }
    return {
        "rx_ref": rx_ref,
        "name": name,
        "spec": spec,
        "dosage_form": dosage_form,
        "generic_name": lookup.generic_name,
        "dose": str(dose) if dose is not None else None,
        "dose_unit": dose_unit,
        "dose_basis": dose_basis,
        "label_version": label.version,
        "states": states,
        "clues": clues,
        "undetermined_reasons": reasons,
        "governance": governance,
        "covered": all(determined.values()),
        "check_matrix": determined,
    }


def review_prescriptions(
    session: Session,
    prescriptions: list[dict[str, Any]],
    version_key: VersionKey,
    *,
    allergies: list[str] | None = None,
    diagnoses: list[dict[str, Any]] | None = None,
    department: str | None = None,
) -> DrugReviewResult:
    """对一批处方执行用药侧核查（闸门二），含两两相互作用（1.9）。"""
    assert_resolved(version_key)
    day = version_key.service_date
    index = load_index(session, day)

    results: list[dict[str, Any]] = []
    all_clues: list[dict[str, Any]] = []
    governance: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}
    covered = 0
    clued = 0
    clean = 0
    check_counts: dict[str, dict[str, int]] = {
        line: {"determined": 0, "undetermined": 0} for line in CHECK_LINES
    }
    group_prescriptions = {GROUP_VIOLATION: 0, GROUP_ADVISORY: 0, GROUP_CANDIDATE: 0}

    for position, prescription in enumerate(prescriptions, start=1):
        rx_ref = str(prescription.get("rx_ref") or f"RX{position}")
        item = evaluate_prescription(
            session, prescription, version_key,
            allergies=allergies, diagnoses=diagnoses, index=index, rx_ref=rx_ref,
        )
        results.append(item)
        all_clues.extend(item["clues"])
        governance.extend(item["governance"])

    # --- 两两相互作用（增量 1.9）---
    # 归一失败的处方**不参与配对**（R6-S3）：拿未归一的原始名去查库，
    # 查不到的原因会被误写成"不在覆盖范围内"，掩盖真正的归一问题。
    resolved = [
        (item["rx_ref"], item["generic_name"])
        for item in results
        if item.get("generic_name")
    ]
    ddi = evaluate_ddi(session, resolved, version_key)
    all_clues.extend(ddi["clues"])
    governance.extend(ddi["governance_backlog"])
    for reason in ddi["reasons"]:
        reasons[reason] = reasons.get(reason, 0) + ddi["reasons"][reason]

    # --- 相互作用这条判定线回填到每张处方（R6-B5）---
    pair_status = ddi.get("pair_status") or {}
    no_library = not ddi.get("libraries")
    for item in results:
        generic = item.get("generic_name")
        rx_ref = item.get("rx_ref")
        if no_library:
            state = "undetermined"
            reason = "DDI 库未导入，相互作用未判定"
        elif not generic:
            state = "undetermined"
            reason = "药品名称未归一，相互作用无法比对"
        else:
            involved = {
                status for pair_ref, status in pair_status.items()
                if generic in pair_ref.split("+")
            }
            if not involved:
                state = "na"          # 该处方不与其他药同用，无药对可比
                reason = None
            elif "undetermined" in involved:
                state = "undetermined"
                reason = "涉及该处方的部分药对未判定，相互作用未判定"
            else:
                state = "checked"
                reason = None
        item["states"]["interaction"] = state
        item["check_matrix"]["interaction"] = state in ("checked", "na")
        if state == "undetermined" and reason:
            item["undetermined_reasons"].append(reason)
        item["covered"] = all(item["check_matrix"].values())

    for item in results:
        for line in CHECK_LINES:
            if item["check_matrix"].get(line):
                check_counts[line]["determined"] += 1
            else:
                check_counts[line]["undetermined"] += 1
        if item["covered"]:
            covered += 1
            if item["clues"]:
                clued += 1
            else:
                clean += 1
        else:
            for reason in item["undetermined_reasons"] or ["未判定"]:
                reasons[reason] = reasons.get(reason, 0) + 1
        seen_groups = {clue.get("group") for clue in item["clues"]}
        for group in seen_groups:
            if group in group_prescriptions:
                group_prescriptions[group] += 1

    # --- 台账接线（R10-B1）：用药侧线索的规则号也从生产规则集解析 ---
    # 用药侧规则的条件形式化目前仍停留在"样例自检"层（label.* / ddi.pair
    # 需要说明书检索结果才能构造事实），这里只接线规则号与命名空间。
    rule_binding = bind_clues(
        session, all_clues,
        day=day,
        regions=canonical_region_codes(version_key),
        department=department,
    )

    total = len(prescriptions)
    coverage = {
        "total_prescriptions": total,
        "covered_prescriptions": covered,
        "clean_prescriptions": clean,
        "clued_prescriptions": clued,
        "undetermined_prescriptions": total - covered,
        "reasons": reasons,
        "clue_count": len(all_clues),
        "violation_clues": sum(1 for c in all_clues if c.get("group") == GROUP_VIOLATION),
        "advisory_clues": sum(1 for c in all_clues if c.get("group") == GROUP_ADVISORY),
        "candidate_clues": sum(1 for c in all_clues if c.get("group") == GROUP_CANDIDATE),
        "violation_prescriptions": group_prescriptions[GROUP_VIOLATION],
        "advisory_prescriptions": group_prescriptions[GROUP_ADVISORY],
        "candidate_prescriptions": group_prescriptions[GROUP_CANDIDATE],
        "check_matrix": check_counts,
        "ddi_pairs_total": ddi["pairs_total"],
        "ddi_pairs_checked": ddi["pairs_checked"],
        "ddi_pairs_undetermined": ddi["pairs_undetermined"],
        "ddi_libraries": ddi["libraries"],
    }
    return DrugReviewResult(
        prescriptions=tuple(results),
        clues=tuple(all_clues),
        coverage=coverage,
        governance_backlog=tuple(governance),
        ddi=ddi,
        rule_binding=rule_binding.to_dict(),
    )
