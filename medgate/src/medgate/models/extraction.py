"""要素抽取留痕（增量 1.19）。

一次抽取 = 一行 `element_extraction`。

**为什么必须留痕**：模型参与输入之后，案件回放（FR-GATE-04）就多了一个
不可复现的环节——同一个 Prompt、同一段材料，换一个模型版本可能抽出
不同结果。所以这里固化的不只是结果，还有**当时用的哪支 Prompt、哪个版本、
哪个模型、抽出来的原文引用**，回放时才能说清"当时凭什么判的"。

追加写不可改（PRD 11.5）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class ElementExtraction(Base):
    """一次要素抽取的完整留痕。"""

    __tablename__ = "element_extraction"
    __table_args__ = (Index("ix_element_extraction_case", "case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))          # ok / degraded / failed / disabled
    prompt_asset: Mapped[str] = mapped_column(String(16))    # PA-01
    prompt_version: Mapped[str] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(64))
    attempts: Mapped[int] = mapped_column(default=0)
    elements_json: Mapped[str | None] = mapped_column(Text)     # 抽出的要素
    missing_json: Mapped[str | None] = mapped_column(Text)       # 要素缺失清单
    guard_json: Mapped[str | None] = mapped_column(Text)         # 注入防护与脱敏明细
    usage_json: Mapped[str | None] = mapped_column(Text)         # token 用量
    created_at: Mapped[datetime] = mapped_column(DateTime)
