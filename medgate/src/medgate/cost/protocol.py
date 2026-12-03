"""协议期支付状态判定（增量 1.16，FR-CAT-07）。

PRD 原文：**系统应支持协议期药品在协议期外的支付状态判定，并输出协议期依据。**

判定四态（只有"协议期内"是确定的）：

  within       协议期内          → 支付状态按正常判定
  expired      协议期已过        → **受控未判定** + 依据（不给拒付结论）
  not_started  协议期未开始      → **受控未判定** + 依据
  none         未登记协议期      → 不判定（不能假设"没有协议期"就没有约束）

为什么协议期外是"未判定"而不是"不予支付"：协议期外可能仍有其他支付途径
（慢病、救助、院内制剂等），系统无权据此下拒付结论——与限价不公开同口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from ..models import CatalogEntry

PROTOCOL_WITHIN = "within"
PROTOCOL_EXPIRED = "expired"
PROTOCOL_NOT_STARTED = "not_started"
PROTOCOL_NONE = "none"


@dataclass(frozen=True)
class ProtocolEvaluation:
    """协议期判定结果。"""

    state: str
    protocol_start: date | None = None
    protocol_end: date | None = None
    scope_text: str | None = None
    reason: str | None = None
    determined: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "protocol_start": self.protocol_start.isoformat() if self.protocol_start else None,
            "protocol_end": self.protocol_end.isoformat() if self.protocol_end else None,
            "scope_text": self.scope_text,
            "reason": self.reason,
            "determined": self.determined,
        }


def evaluate_protocol_status(
    session: Session,
    entry: CatalogEntry,
    day: date,
) -> ProtocolEvaluation:
    """判定某目录条目在就诊当日的协议期状态。"""
    protocol = getattr(entry, "protocol", None)
    if protocol is None:
        return ProtocolEvaluation(
            state=PROTOCOL_NONE,
            reason="目录条目未登记协议期，支付状态不可判定（不假设没有协议期就没有约束）",
            determined=False,
        )
    start = protocol.protocol_start
    end = protocol.protocol_end
    if start is None and end is None:
        return ProtocolEvaluation(
            state=PROTOCOL_NONE,
            protocol_start=start, protocol_end=end, scope_text=protocol.scope_text,
            reason="协议期起止均未登记，支付状态不可判定",
            determined=False,
        )
    if end is None:
        # 兜底：**没有截止日** → 不得读成"永远在协议期内"。
        # 「有起始无截止」= 协议期不可判定（不给拒付结论）。
        #
        # R12-S-19'：此前条件是 `end is None and scope_text 非空`，
        # 于是「有起始无截止**且协议期文本也为空**」的形状落到末尾
        # PROTOCOL_WITHIN（determined=True）—— 不可判定被读成"在协议期内"。
        # 兜底条件只该看**截止日**，与有没有文本无关。
        reason = (
            "协议期截止日缺失，支付状态不可判定（不给拒付结论）"
            if (protocol.scope_text or "").strip()
            else "协议期截止日缺失且无协议期文本，支付状态不可判定（不给拒付结论）"
        )
        return ProtocolEvaluation(
            state=PROTOCOL_NONE,
            protocol_start=start, protocol_end=end, scope_text=protocol.scope_text,
            reason=reason,
            determined=False,
        )
    if start is not None and day < start:
        return ProtocolEvaluation(
            state=PROTOCOL_NOT_STARTED,
            protocol_start=start, protocol_end=end, scope_text=protocol.scope_text,
            reason=f"协议期自 {start.isoformat()} 起，当日 {day.isoformat()} 尚未生效，"
                   "支付状态不可判定",
            determined=False,
        )
    if end is not None and day > end:
        return ProtocolEvaluation(
            state=PROTOCOL_EXPIRED,
            protocol_start=start, protocol_end=end, scope_text=protocol.scope_text,
            reason=f"协议期已于 {end.isoformat()} 结束，当日 {day.isoformat()} 不在协议期内，"
                   "支付状态不可判定（不给拒付结论）",
            determined=False,
        )
    return ProtocolEvaluation(
        state=PROTOCOL_WITHIN,
        protocol_start=start, protocol_end=end, scope_text=protocol.scope_text,
        reason=None,
        determined=True,
    )
