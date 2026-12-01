"""案件、签核与审计事件（增量 1.11）。

对应 PRD 8.5 状态机、6.6 FR-GATE-01~07、8.6 Handoff、11.5 留痕审计。

三张表：

  case_record     案件主表：版本快照、状态、handoff 快照、覆盖率、审计引用
  signoff_record  签核记录：**六要素**（签核人 / 角色 / 时间 / 结论 / 理由 /
                  所依据的线索集合版本快照）——缺任一项即阻断归档（HB-11）
  audit_event     审计事件流（PRD 8.11）：签核、驳回、升级、冲突、降级、丢弃

**追加写不可改**：签核记录与审计事件只插入，不更新不删除（PRD 11.5）。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

# 案件状态（PRD 8.5 状态机）
CASE_REVIEWING = "REVIEWING"
CASE_G1_PENDING = "G1_PENDING"
CASE_G1_COST_SIGNED = "G1_COST_SIGNED"
CASE_G1_DRUG_SIGNED = "G1_DRUG_SIGNED"
CASE_G1_BOTH_SIGNED = "G1_BOTH_SIGNED"
CASE_G1_REJECTED = "G1_REJECTED"
CASE_APPEALED = "APPEALED"
CASE_APPEAL_PACKET = "APPEAL_PACKET"
CASE_G2_PENDING = "G2_PENDING"
CASE_G1_SIGNED_OVERRIDE = "G1_SIGNED_OVERRIDE"
CASE_G2_UPHELD = "G2_UPHELD"
CASE_RULE_FIX = "RULE_FIX"
CASE_ARCHIVING = "ARCHIVING"
CASE_ARCHIVED = "ARCHIVED"

# 签核闸门
GATE_COST = "cost"
GATE_DRUG = "drug"
GATE_CROSS = "cross"


class CaseRecord(Base):
    """一件业务件（及其版本快照与 handoff）。"""

    __tablename__ = "case_record"
    __table_args__ = (UniqueConstraint("case_id", name="uq_case_record"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    region: Mapped[str | None] = mapped_column(String(64))
    service_date: Mapped[date | None] = mapped_column(Date)
    catalog_version: Mapped[str | None] = mapped_column(String(32))
    version_triple: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default=CASE_REVIEWING)
    handoff_json: Mapped[str | None] = mapped_column(Text)
    raw_json: Mapped[str | None] = mapped_column(Text)        # 原始记录（证据包第一层）   # 快照：JSON
    coverage_json: Mapped[str | None] = mapped_column(Text)
    audit_ref: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class SignoffRecord(Base):
    """一条签核记录（六要素齐备，PRD FR-GATE-03 / HB-11）。"""

    __tablename__ = "signoff_record"
    __table_args__ = (
        UniqueConstraint("case_id", "gate", "role", name="uq_signoff_case_gate_role"),
        Index("ix_signoff_case", "case_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    gate: Mapped[str] = mapped_column(String(16))
    role: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(64))
    conclusion: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text)
    clue_snapshot: Mapped[str | None] = mapped_column(Text)  # 所依据的线索集合版本快照
    version_triple: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)


class AuditEvent(Base):
    """审计事件流（PRD 8.11 / 11.5）：追加写不可改。"""

    __tablename__ = "audit_event"
    __table_args__ = (Index("ix_audit_case", "case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(48))
    payload_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
