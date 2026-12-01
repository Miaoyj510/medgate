"""药品说明书结构化字段（增量 1.8；第 5 轮评审 R5-B3 修订版）。

对应 PRD FR-DRUG-01/02/04：禁忌、相互作用、剂量、适应症、黑框警告——五个字段
都能定位到说明书原文出处（字段名 + 版本 + 出处），线索四要素齐形。

结构化只保留**判定需要的最小片段**：
  · 禁忌与过敏原关键词（用于配伍禁忌判定）
  · 每日最大剂量 + 单位、单次最大剂量 + 单位（用于剂量异常判定）
  · 适应症文本与要素名称（用于适应症候选比对）
  · 黑框警告全文（用于显著提示）

**剂型是必填维度**（R5-B3）：唯一键含剂型，与目录主键
（目录版本 / 通用名 / 剂型 / 规格）对齐。缺剂型时同名同规格不同剂型
（缓释片 vs 普通片、胶囊 vs 片）会互相整行覆盖，把剂量上限与禁忌都取错版本。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import Date, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class DrugLabel(Base):
    __tablename__ = "drug_label"
    __table_args__ = (
        UniqueConstraint(
            "generic_name", "dosage_form", "spec", "version", name="uq_drug_label"
        ),
        Index("ix_drug_label_name", "generic_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    generic_name: Mapped[str] = mapped_column(String(128))
    dosage_form: Mapped[str] = mapped_column(String(64))     # 剂型（必填，R5-B3）
    spec: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(32))
    contraindication_text: Mapped[str | None] = mapped_column(Text)
    allergen_keywords: Mapped[str | None] = mapped_column(Text)   # 逗号分隔
    interaction_text: Mapped[str | None] = mapped_column(Text)
    dosage_text: Mapped[str | None] = mapped_column(Text)
    max_dose_per_day: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    dose_unit: Mapped[str | None] = mapped_column(String(16))     # mg / g / 片…
    max_dose_per_single: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    max_duration_days: Mapped[int | None] = mapped_column(Integer)  # 疗程上限（FR-DRUG-01）
    indication_text: Mapped[str | None] = mapped_column(Text)
    indication_elements: Mapped[str | None] = mapped_column(Text)  # 逗号分隔的要素名
    boxed_warning: Mapped[str | None] = mapped_column(Text)
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))
