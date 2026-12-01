"""申诉与证据包（增量 1.12）。

对应 PRD 6.5 FR-APPEAL-01~05、8.9 申诉回环、11.5 留痕审计。

三张表：

  appeal_record   申诉单：锚定到 **clue_id**（不针对整体，FR-APPEAL-01），
                  强制填写申诉理由与期望处置
  evidence_pack   六层证据包（FR-APPEAL-03）：
                  原始记录 → 编码 → 目录条目 → 规则条款 → 判定链路 → 人工签核轨迹
                  缺任一层即不齐 → 阻断（HB-7）
  appeal_snapshot 申诉时点的**不可变快照**（FR-APPEAL-02）：
                  申诉复核必须以快照为准，**禁止用最新版重算**（HB-10）

为什么快照必须不可变：目录年度换版会让原依据失效，
若复核时按最新版重算，结论就不可回放，也就无法解释"当时为什么这么判"。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

# 申诉单状态
APPEAL_SUBMITTED = "submitted"
APPEAL_PACKET_READY = "packet_ready"
APPEAL_PENDING_REVIEW = "pending_review"
APPEAL_DECIDED = "decided"
APPEAL_REPLAY_UNAVAILABLE = "replay_unavailable"   # HB-10：依据不可复现

# 六层证据包（FR-APPEAL-03）
LAYER_RAW = "原始记录"
LAYER_CODING = "编码"
LAYER_CATALOG = "目录条目"
LAYER_RULE = "规则条款"
LAYER_CHAIN = "判定链路"
LAYER_SIGNOFF = "人工签核轨迹"
EVIDENCE_LAYERS = (
    LAYER_RAW, LAYER_CODING, LAYER_CATALOG, LAYER_RULE, LAYER_CHAIN, LAYER_SIGNOFF,
)


class AppealRecord(Base):
    """一条申诉（锚定到具体线索）。"""

    __tablename__ = "appeal_record"
    __table_args__ = (Index("ix_appeal_case", "case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    clue_id: Mapped[str] = mapped_column(String(128))
    appellant_role: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(Text)             # 强制填写（FR-APPEAL-01）
    expected_action: Mapped[str] = mapped_column(Text)     # 期望处置（强制填写）
    status: Mapped[str] = mapped_column(String(32), default=APPEAL_SUBMITTED)
    decision: Mapped[str | None] = mapped_column(String(32))
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_role: Mapped[str | None] = mapped_column(String(32))
    decision_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)


class EvidencePack(Base):
    """六层证据包。"""

    __tablename__ = "evidence_pack"
    __table_args__ = (Index("ix_pack_appeal", "appeal_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    appeal_id: Mapped[int] = mapped_column(Integer)
    case_id: Mapped[str] = mapped_column(String(64))
    snapshot_id: Mapped[int | None] = mapped_column(Integer)   # 绑死"包来自哪个快照"
    layers_json: Mapped[str | None] = mapped_column(Text)
    missing_layers: Mapped[str | None] = mapped_column(Text)   # 逗号分隔
    complete: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class AppealSnapshot(Base):
    """申诉时点的不可变快照（禁止用最新版重算，HB-10）。"""

    __tablename__ = "appeal_snapshot"
    __table_args__ = (Index("ix_snapshot_case", "case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    version_triple: Mapped[str | None] = mapped_column(String(64))
    handoff_json: Mapped[str | None] = mapped_column(Text)
    clues_json: Mapped[str | None] = mapped_column(Text)
    signoffs_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
