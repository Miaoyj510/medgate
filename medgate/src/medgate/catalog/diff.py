"""编码库月度版本差异与人工确认（增量 1.16，FR-CAT-04）。

PRD 原文：**编码库应支持月度版本快照与差异比对；新版本到达时生成
「新增/变更/停用」映射差异清单，不自动替换生产映射。**

两条纪律：

  1. **版本 = 生效月份**。编码库按月更新，`code_mapping.effective_from`
     的月份就是它的版本号（"2026-01"），快照 = 某月末仍在生效的那一版。
  2. **不自动替换生产映射**：院内码 ↔ 医保码 的现行映射（`code_mapping_link`）
     在差异确认前**一律不动**。差异只进待确认清单，由人工逐条确认。
"""

from __future__ import annotations

import calendar
import json
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import CodeDiff, CodeMapping

CHANGE_ADDED = "added"
CHANGE_REMOVED = "removed"
CHANGE_CHANGED = "changed"

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"


def _month_end(label: str) -> date:
    """"2026-01" → 该月最后一天。"""
    parts = str(label).split("-")
    year, month = int(parts[0]), int(parts[1])
    return date(year, month, calendar.monthrange(year, month)[1])


def _snapshot(session: Session, label: str) -> dict[tuple[str, str], CodeMapping]:
    """某个月份末的编码库快照：(体系, 码) → 条目。"""
    end = _month_end(label)
    rows = session.scalars(select(CodeMapping)).all()
    out: dict[tuple[str, str], CodeMapping] = {}
    for row in rows:
        if row.effective_from > end:
            continue
        if row.effective_to is not None and row.effective_to < end:
            continue
        out[(row.code_system, row.code)] = row
    return out


def diff_code_versions(session: Session, from_version: str, to_version: str) -> list[dict[str, Any]]:
    """比较两个编码库月度版本，产出「新增 / 变更 / 停用」差异清单。"""
    old = _snapshot(session, from_version)
    new = _snapshot(session, to_version)
    diffs: list[dict[str, Any]] = []
    for key in sorted(set(old) | set(new)):
        code_system, code = key
        a, b = old.get(key), new.get(key)
        if a is None and b is not None:
            diffs.append({
                "change_type": CHANGE_ADDED, "code_system": code_system, "code": code,
                "old_value": None,
                "new_value": {"name": b.name, "class_flag": b.class_flag},
                "detail": f"编码 {code}（{code_system}）在 {to_version} 新增",
            })
        elif a is not None and b is None:
            diffs.append({
                "change_type": CHANGE_REMOVED, "code_system": code_system, "code": code,
                "old_value": {"name": a.name, "class_flag": a.class_flag},
                "new_value": None,
                "detail": f"编码 {code}（{code_system}）在 {to_version} 停用",
            })
        else:
            assert a is not None and b is not None
            if a.name != b.name or a.class_flag != b.class_flag:
                diffs.append({
                    "change_type": CHANGE_CHANGED, "code_system": code_system, "code": code,
                    "old_value": {"name": a.name, "class_flag": a.class_flag},
                    "new_value": {"name": b.name, "class_flag": b.class_flag},
                    "detail": f"编码 {code}（{code_system}）在 {to_version} 变更",
                })
    return diffs


def _dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def persist_code_diff(
    session: Session,
    diffs: list[dict[str, Any]],
    *,
    from_version: str,
    to_version: str,
    detected_at: date | None = None,
) -> int:
    """把差异清单落库（待确认）。生产映射不受影响。"""
    written = 0
    for item in diffs:
        exists = session.scalars(
            select(CodeDiff).where(
                CodeDiff.from_version == from_version,
                CodeDiff.to_version == to_version,
                CodeDiff.change_type == item["change_type"],
                CodeDiff.code_system == item["code_system"],
                CodeDiff.code == item["code"],
            )
        ).first()
        if exists is not None:
            continue
        session.add(CodeDiff(
            from_version=from_version, to_version=to_version,
            change_type=item["change_type"],
            code_system=item["code_system"], code=item["code"],
            old_value=_dump(item.get("old_value")),
            new_value=_dump(item.get("new_value")),
            detail=item.get("detail"),
            status=STATUS_PENDING,
            detected_at=detected_at or date.today(),
        ))
        written += 1
    session.flush()
    return written


def list_code_diff(session: Session, status: str | None = None) -> list[dict[str, Any]]:
    stmt = select(CodeDiff).order_by(CodeDiff.id)
    if status:
        stmt = stmt.where(CodeDiff.status == status)
    rows = session.scalars(stmt).all()
    return [
        {
            "id": row.id, "from_version": row.from_version, "to_version": row.to_version,
            "change_type": row.change_type, "code_system": row.code_system, "code": row.code,
            "old_value": row.old_value, "new_value": row.new_value, "detail": row.detail,
            "status": row.status, "reviewed_by": row.reviewed_by,
            "reviewed_at": row.reviewed_at.isoformat() if row.reviewed_at else None,
            "review_note": row.review_note,
        }
        for row in rows
    ]


def approve_code_diff(
    session: Session,
    diff_id: int,
    *,
    reviewer: str,
    decision: str,
    note: str | None = None,
) -> dict[str, Any]:
    """人工确认一条编码差异（FR-CAT-04 的"人工确认后才替换"这一步）。

    这里**只登记确认结论**；生产映射（院内码 ↔ 医保码）的替换属于
    映射维护流程（FR-CAT-08），不在本函数里自动改。
    """
    row = session.get(CodeDiff, diff_id)
    if row is None:
        return {"ok": False, "reason": f"差异记录 {diff_id} 不存在"}
    if not reviewer:
        return {"ok": False, "reason": "必须记录确认人"}
    if decision not in (STATUS_APPROVED, STATUS_REJECTED):
        return {"ok": False, "reason": "确认结论只能是 approved 或 rejected"}
    row.status = decision
    row.reviewed_by = reviewer
    row.reviewed_at = datetime.now()
    row.review_note = note
    session.flush()
    return {"ok": True, "id": row.id, "status": row.status}
