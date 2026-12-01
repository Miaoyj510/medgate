"""DDI 相互作用图谱（增量 1.9）。

对应 PRD 9.3「DDI 关系索引」与 FR-DRUG-01/05：

  · **药品对**是粒度，不是全文检索：两两之间有（或没有）一条带分级的规则；
  · 严重程度**必须来自数据自带**（禁用 / 禁忌 / 严重 / 中等 / 轻微），
    不允许模型凭常识判断"这两个药有相互作用"；
  · 每条规则带机制描述与管理策略（FR-DRUG-05 展示层要附管理策略）。

两张表：

  ddi_rule   药品对规则：drug_a / drug_b / severity / mechanism / management
  ddi_scope  **库覆盖范围**：该库版本覆盖了哪些通用名。

为什么要有 ddi_scope：没有它，"库里查不到这一对"就等于"这两个药没有相互作用"，
那是把"没有数据"当成"没有问题"——本项目已因此翻了五次车。
有了覆盖范围才能区分：

  两药都在库覆盖范围内、且无规则 → 无已知相互作用（已核，无线索）
  任一药不在库覆盖范围内           → 未判定（库未覆盖该药对），进治理待办
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Date, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

# 严重程度分级（FR-DRUG-05：采用 DDI 数据自带分级）
SEVERITY_FORBIDDEN = "禁用"
SEVERITY_CONTRAINDICATED = "禁忌"
SEVERITY_SEVERE = "严重"
SEVERITY_MODERATE = "中等"
SEVERITY_MILD = "轻微"

SEVERITIES = (
    SEVERITY_FORBIDDEN,
    SEVERITY_CONTRAINDICATED,
    SEVERITY_SEVERE,
    SEVERITY_MODERATE,
    SEVERITY_MILD,
)


class DdiRule(Base):
    """一条药品对相互作用规则。"""

    __tablename__ = "ddi_rule"
    __table_args__ = (
        UniqueConstraint(
            "drug_a", "drug_b", "library_version", "effective_from",
            name="uq_ddi_rule",
        ),
        Index("ix_ddi_rule_drug_a", "drug_a"),
        Index("ix_ddi_rule_drug_b", "drug_b"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    drug_a: Mapped[str] = mapped_column(String(128))
    drug_b: Mapped[str] = mapped_column(String(128))
    severity: Mapped[str] = mapped_column(String(16))
    mechanism: Mapped[str | None] = mapped_column(Text)
    management: Mapped[str | None] = mapped_column(Text)
    library_version: Mapped[str] = mapped_column(String(32))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))


class DdiScope(Base):
    """某个 DDI 库版本覆盖的通用名清单。"""

    __tablename__ = "ddi_scope"
    __table_args__ = (
        UniqueConstraint("library_version", "generic_name", name="uq_ddi_scope"),
        Index("ix_ddi_scope_name", "generic_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    library_version: Mapped[str] = mapped_column(String(32))
    generic_name: Mapped[str] = mapped_column(String(128))
    source_ref: Mapped[str | None] = mapped_column(String(256))
