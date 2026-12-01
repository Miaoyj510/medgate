"""限定支付范围要素词典（第 4 轮评审 R4-Q3 / R4-B3）。

要素必须是**有身份的编码对象**，不能只是文本：
  · 要素有自己的编码、名称、父要素与别名；
  · 父要素与别名决定"条款文本里到底要哪几个要素"（最长匹配 + 占用），
    否则「限用于 2 型糖尿病患者」会被「糖尿病」这个宽标签污染成两个要素；
  · 要素有生效区间，可按版本治理；
  · 词典可由人工维护（导入器），不再完全依赖诊断映射的 scope_tags。

诊断映射仍可写 scope_tags（写要素名称），解析时按名称/别名映射回要素编码。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Date, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class ScopeElement(Base):
    __tablename__ = "scope_element"
    __table_args__ = (
        UniqueConstraint("code", name="uq_scope_element"),
        Index("ix_scope_element_name", "name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(48))          # 要素编码，如 E-DM-2TYPE
    name: Mapped[str] = mapped_column(String(128))          # 要素名称
    parent_code: Mapped[str | None] = mapped_column(String(48))
    aliases: Mapped[str | None] = mapped_column(Text)       # 逗号分隔的别名
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))
