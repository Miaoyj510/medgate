"""DDI 相互作用图谱（增量 1.9；第 6 轮评审修订版）。

对应 PRD 9.3「DDI 关系索引」与 FR-DRUG-01/02/05：

  · **药品对**是粒度，不是全文检索：两两之间有（或没有）一条带分级的规则；
  · 严重程度**必须来自数据自带**（禁用 / 禁忌 / 严重 / 中等 / 轻微），
    不允许模型凭常识判断"这两个药有相互作用"；
  · 每条规则带机制描述与管理策略（FR-DRUG-05 展示层要附管理策略）。

三张表（第 6 轮评审 R6-B2 / R6-B3 / R6-Q2 修订）：

  ddi_library  库版本元信息：优先级、来源、生效区间。
               多库并存是常态（院内库 + 国家级库），必须**声明优先级**，
               否则判定端只能静默按库名字典序择一（R6-B2）。
  ddi_scope    **库覆盖范围**：该库版本覆盖哪些通用名，且**带生效区间**，
               与规则表同口径——否则"库覆盖了"这个事实无法随版本切换复原（HB-10）。
  ddi_rule     药品对规则：drug_a / drug_b / severity / mechanism / management。

为什么要有 ddi_scope：没有它，"库里查不到这一对"就等于"这两个药没有相互作用"，
那是把"没有数据"当成"没有问题"——本项目已因此翻了五次车。
有了覆盖范围还要**校验**：声称覆盖但该库该药一条规则都没有的，
在导入期就要报 warning（R6-B3），否则这张表本身会变成新的"看起来很全"的数据源。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Boolean, Date, Index, Integer, String, Text, UniqueConstraint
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


class DdiLibrary(Base):
    """一个 DDI 库版本的元信息。

    `priority` 越小越优先。同一药对命中多个库时按优先级取；
    同优先级的多个库同时命中 → 判未判定（不得静默择一，R6-B2）。
    """

    __tablename__ = "ddi_library"
    __table_args__ = (
        UniqueConstraint("library_version", name="uq_ddi_library"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    library_version: Mapped[str] = mapped_column(String(32))
    priority: Mapped[int] = mapped_column(Integer, default=100)
    # 覆盖完整性声明：True = 该库对 ddi_scope 里的药**确实查过且无相互作用**；
    # False/None = 只能说"库里提到过这个药"，不能说"它没有相互作用"（R7-Q4）。
    coverage_complete: Mapped[bool] = mapped_column(Boolean, default=False)
    source_ref: Mapped[str | None] = mapped_column(String(256))
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)


class DdiScope(Base):
    """某个 DDI 库版本覆盖的通用名清单（带生效区间）。"""

    __tablename__ = "ddi_scope"
    __table_args__ = (
        UniqueConstraint("library_version", "generic_name", name="uq_ddi_scope"),
        Index("ix_ddi_scope_name", "generic_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    library_version: Mapped[str] = mapped_column(String(32))
    generic_name: Mapped[str] = mapped_column(String(128))
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))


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
