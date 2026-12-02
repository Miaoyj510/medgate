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

from sqlalchemy import Date, DateTime, Index, Integer, String, Text, UniqueConstraint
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
    """一件业务件（及其版本快照与 handoff）。

    `round` 是**重提轮次**（R7-B3）：驳回 → 退回医师 → 改后重提会开新一轮，
    旧轮次的签核记录**保留**（追加写不可改），但归档只看当前轮次。
    """

    __tablename__ = "case_record"
    __table_args__ = (UniqueConstraint("case_id", name="uq_case_record"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    region: Mapped[str | None] = mapped_column(String(64))
    service_date: Mapped[date | None] = mapped_column(Date)
    catalog_version: Mapped[str | None] = mapped_column(String(32))
    version_triple: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32), default=CASE_REVIEWING)
    round: Mapped[int] = mapped_column(Integer, default=1)
    handoff_json: Mapped[str | None] = mapped_column(Text)      # 快照：JSON
    raw_json: Mapped[str | None] = mapped_column(Text)          # 原始记录（证据包第一层）
    coverage_json: Mapped[str | None] = mapped_column(Text)
    audit_ref: Mapped[str | None] = mapped_column(String(128))
    pending_actions_json: Mapped[str | None] = mapped_column(Text)  # 待办与到期（FR-GATE-02/DG-9）
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime)
    degradation_ack: Mapped[str | None] = mapped_column(Text)   # 降级经人工确认
    version_key_json: Mapped[str | None] = mapped_column(Text)  # 完整版本键（案件回放用）
    created_at: Mapped[datetime] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class SignoffRecord(Base):
    """一条签核记录（六要素齐备，PRD FR-GATE-03 / HB-11）。

    唯一键含**轮次**：重提后同一岗位可以再签一次，旧记录保留但不参与归档判定。
    `covers_json` 记录签核人声明"我只处置这几条线索"（R7-Q2 ①）。
    """

    __tablename__ = "signoff_record"
    __table_args__ = (
        UniqueConstraint("case_id", "round", "gate", "role", name="uq_signoff_case_gate_role"),
        Index("ix_signoff_case", "case_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    round: Mapped[int] = mapped_column(Integer, default=1)
    gate: Mapped[str] = mapped_column(String(16))
    role: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(64))
    conclusion: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text)
    clue_snapshot: Mapped[str | None] = mapped_column(Text)  # 所依据的线索集合版本快照
    covers_json: Mapped[str | None] = mapped_column(Text)     # 声明负责的线索子集
    version_triple: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime)


CASE_BLOCKED = "BLOCKED"


class SignerRegistry(Base):
    """签核人资格表（HB-9「含代签」的落地依据，R7-B4）。

    权限模型（PRD 8.8 / 9.8）尚未接入，这里先用一张**静态登记表**兜底：
    一个自然人登记了哪些角色，就只能签哪些闸门；两岗若是同一人，
    由 `sign()` 额外拦截（FR-GATE-01「同一角色不得签另一侧」）。
    """

    __tablename__ = "signer_registry"
    __table_args__ = (
        UniqueConstraint("actor", "role", name="uq_signer_actor_role"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(32))
    source_ref: Mapped[str | None] = mapped_column(String(256))
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)


class ApiCredential(Base):
    """接口调用凭据（token → 账户，R10-B7）。

    此前接口身份只凭 `X-Actor` 明文头查资格表 —— 任何人冒用已登记名
    （例如"李医保"）就能签 cost / drug，成本侧与用药侧结论都可被代签。

    现在：调用方必须出示本表登记的凭据，且**凭据与账户一一对应**；
    凭据只存哈希（sha256），不存明文，泄露的库也拿不到可用令牌。
    """

    __tablename__ = "api_credential"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_api_credential_token"),
        Index("ix_api_credential_actor", "actor"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(64))
    token_hash: Mapped[str] = mapped_column(String(64))
    label: Mapped[str | None] = mapped_column(String(128))
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)


class AuditEvent(Base):
    """审计事件流（PRD 8.11 / 11.5）：追加写不可改。"""

    __tablename__ = "audit_event"
    __table_args__ = (Index("ix_audit_case", "case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(48))
    payload_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class Notification(Base):
    """人工侧通知（FR-GATE-02 双向提醒 / DG-9 超时升级）。

    此前"通知另一方"只落一行审计，**没有投递记录**：
    被驳回的一方不知道自己被挂起，只会继续签。通知必须有投递与已读时间，
    否则"双向提醒"只是说说而已。
    """

    __tablename__ = "notification"
    __table_args__ = (Index("ix_notification_case", "case_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))     # rejected / pending / overdue / escalated
    recipient_role: Mapped[str | None] = mapped_column(String(32))
    channel: Mapped[str | None] = mapped_column(String(32))
    payload_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)
    read_at: Mapped[datetime | None] = mapped_column(DateTime)


class WithdrawnClue(Base):
    """被申诉撤销的线索（FR-APPEAL-04）。

    「撤销线索」此前只改了案件状态，**那条线索本身还在结果里**——
    撤销必须真正落到卷宗上，否则界面仍会把它当现行线索展示。
    """

    __tablename__ = "withdrawn_clue"
    __table_args__ = (
        UniqueConstraint("case_id", "clue_id", name="uq_withdrawn_clue"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    clue_id: Mapped[str] = mapped_column(String(128))
    appeal_id: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str | None] = mapped_column(Text)
    withdrawn_by: Mapped[str | None] = mapped_column(String(64))
    withdrawn_at: Mapped[datetime] = mapped_column(DateTime)
