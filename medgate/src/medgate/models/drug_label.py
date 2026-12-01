"""药品说明书结构化字段（增量 1.8，闸门二的知识来源）。

对应 PRD FR-DRUG-01/02/04：禁忌、相互作用、剂量、适应症、黑框警告——五个字段
都能定位到说明书原文出处（字段名 + 版本 + 出处），线索四要素齐形。

结构化只保留**判定需要的最小片段**：
  · 禁忌与过敏原关键词（用于配伍禁忌判定）
  · 每日最大剂量 + 单位（用于剂量异常判定）
  · 适应症文本与要素名称（用于适应症候选比对）
  · 黑框警告全文（用于显著提示）
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import Date, Index, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class DrugLabel(Base):
    __tablename__ = "drug_label"
    __table_args__ = (
        UniqueConstraint("generic_name", "spec", "version", name="uq_drug_label"),
        Index("ix_drug_label_name", "generic_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    generic_name: Mapped[str] = mapped_column(String(128))
    spec: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(32))
    contraindication_text: Mapped[str | None] = mapped_column(Text)
    allergen_keywords: Mapped[str | None] = mapped_column(Text)   # 逗号分隔
    interaction_text: Mapped[str | None] = mapped_column(Text)
    dosage_text: Mapped[str | None] = mapped_column(Text)
    max_dose_per_day: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    dose_unit: Mapped[str | None] = mapped_column(String(16))     # mg / g / 片…
    indication_text: Mapped[str | None] = mapped_column(Text)
    indication_elements: Mapped[str | None] = mapped_column(Text)  # 逗号分隔的要素名
    boxed_warning: Mapped[str | None] = mapped_column(Text)
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))
