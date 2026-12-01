"""医保编码库条目（PRD 9.2.1 / 9.7）。

五大编码库：药品分类与代码、医用耗材、ICD-10、ICD-9-CM3、医疗服务项目。
编码库**月度更新**，因此每条记录都带生效区间与来源，版本键的「编码维度」取
就诊日期当时生效的最新一版（见 catalog/version.py）。

本表只承载编码条目本身；院内码 ↔ 医保码的映射关系与待办池属增量 1.5。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

CODE_SYSTEMS = ("药品分类与代码", "医用耗材", "ICD-10", "ICD-9-CM3", "医疗服务项目")


class CodeMapping(Base):
    __tablename__ = "code_mapping"
    __table_args__ = (
        UniqueConstraint("code_system", "code", "effective_from", name="uq_code_entry"),
        Index("ix_code_system_code", "code_system", "code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    code_system: Mapped[str] = mapped_column(String(32))
    code: Mapped[str] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String(128))
    class_flag: Mapped[str | None] = mapped_column(String(4))   # 甲 / 乙（目录标识）
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))


class CodeDiff(Base):
    """编码库月度版本差异清单（FR-CAT-04）。

    编码库月度更新，新版本到达时先算「新增 / 变更 / 停用」清单，
    **不自动替换生产映射**（院内码 ↔ 医保码 的现行映射保持不变），
    人工确认后才由 `approve_code_diff()` 推进。
    """

    __tablename__ = "code_diff"
    __table_args__ = (
        UniqueConstraint("from_version", "to_version", "change_type", "code_system",
                        "code", name="uq_code_diff"),
        Index("ix_code_diff_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    from_version: Mapped[str] = mapped_column(String(32))
    to_version: Mapped[str] = mapped_column(String(32))
    change_type: Mapped[str] = mapped_column(String(16))   # added / removed / changed
    code_system: Mapped[str] = mapped_column(String(32))
    code: Mapped[str] = mapped_column(String(32))
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)
    detail: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    reviewed_by: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime)
    review_note: Mapped[str | None] = mapped_column(Text)
    detected_at: Mapped[date | None] = mapped_column(Date)
