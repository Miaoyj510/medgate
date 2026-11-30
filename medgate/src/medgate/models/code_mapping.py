"""院内编码与医保编码的映射（PRD 9.7 四套编码映射）。

M1 药品映射 / M2 耗材映射 → CodeMappingLink（用 mapping_type 区分）
M3 诊断映射            → DiagnosisMapping（额外承载"限定支付范围要素标签"，供 1.6 使用）
M4 医疗服务项目映射     → ServiceItemMapping（额外承载新项目 ↔ 旧项目对应与价格版本）

映射一律带生效区间与来源：编码库月度更新，映射也会随之变化，
判定时必须按就诊日期取当时生效的那一版（NFR-03）。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Boolean, Date, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

MAPPING_DRUG = "drug"              # M1
MAPPING_CONSUMABLE = "consumable"  # M2
MAPPING_DIAGNOSIS = "diagnosis"    # M3
MAPPING_SERVICE_ITEM = "service_item"  # M4


class CodeMappingLink(Base):
    """院内码 ↔ 医保码（药品 / 耗材）。"""

    __tablename__ = "code_mapping_link"
    __table_args__ = (
        UniqueConstraint("mapping_type", "local_code", "code", "effective_from",
                         name="uq_code_link"),
        Index("ix_code_link_local", "mapping_type", "local_code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    mapping_type: Mapped[str] = mapped_column(String(24))
    local_code: Mapped[str] = mapped_column(String(48))
    local_name: Mapped[str | None] = mapped_column(String(128))
    code_system: Mapped[str] = mapped_column(String(32))
    code: Mapped[str] = mapped_column(String(32))
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True)
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))


class DiagnosisMapping(Base):
    """院内诊断码 ↔ ICD 编码 ↔ 限定支付范围要素标签（M3）。

    scope_tags 是"限定支付范围要素"的关键词集合：目录备注里的限定条件
    （如「限用于 2 型糖尿病患者」）要靠它与病例诊断比对（增量 1.6）。
    """

    __tablename__ = "diagnosis_mapping"
    __table_args__ = (
        UniqueConstraint("local_code", "icd_code", "effective_from", name="uq_diag_link"),
        Index("ix_diag_local", "local_code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    local_code: Mapped[str] = mapped_column(String(48))
    local_name: Mapped[str | None] = mapped_column(String(128))
    icd_code: Mapped[str] = mapped_column(String(32))
    icd_name: Mapped[str | None] = mapped_column(String(128))
    scope_tags: Mapped[str | None] = mapped_column(Text)   # 逗号分隔的要素标签
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))


class ServiceItemMapping(Base):
    """院内收费项目 ↔ 医疗服务项目编码（M4），含新项目 ↔ 旧项目对应。"""

    __tablename__ = "service_item_mapping"
    __table_args__ = (
        UniqueConstraint("local_code", "service_code", "effective_from", name="uq_service_link"),
        Index("ix_service_local", "local_code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    local_code: Mapped[str] = mapped_column(String(48))
    local_name: Mapped[str | None] = mapped_column(String(128))
    service_code: Mapped[str] = mapped_column(String(32))
    service_name: Mapped[str | None] = mapped_column(String(128))
    old_service_code: Mapped[str | None] = mapped_column(String(32))  # 新项目 ↔ 旧项目
    price_version: Mapped[str | None] = mapped_column(String(32))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))
