"""规则号注册表（增量 1.13，R7-S9）。

线索与卷宗里**只存 code**；台账改号不能回头改历史卷宗，
所以 code → 台账号的映射按启用区间留在这里，回放时按当时版本解析。
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..catalog.importer import ImportReport, RowIssue, _parse_date, read_rows
from ..codes import CATEGORY_GROUP  # noqa: F401  （导入即校验枚举可用）
from ..models import RuleCodeRegistry

FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "code": ("规则号", "稳定编号", "code"),
    "official_no": ("台账号", "正式编号", "official_no"),
    "source": ("来源", "规则来源", "source"),
    "effective_from": ("启用日期", "生效日期"),
    "effective_to": ("停用日期", "失效日期"),
    "note": ("备注", "note"),
}
_LOOKUP = {alias: internal for internal, aliases in FIELD_ALIASES.items() for alias in aliases}


def import_rule_codes(path: str | Path, session: Session) -> ImportReport:
    """导入 code → 台账号 的映射（按启用区间，允许历史多版本）。"""
    report = ImportReport(source=str(path))
    seen: set[tuple[str, str]] = set()
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row: dict[str, Any] = {}
        for key, value in raw_row.items():
            internal = _LOOKUP.get(str(key).strip())
            if internal is None:
                continue
            row[internal] = "" if value is None else str(value).strip()
        code = row.get("code") or ""
        eff_from = _parse_date(row.get("effective_from"))
        eff_to = _parse_date(row.get("effective_to"))
        problems: list[RowIssue] = []
        if not code:
            problems.append(RowIssue(idx, "error", "规则号", "缺少规则号", raw_row))
        if eff_from is None:
            problems.append(RowIssue(idx, "error", "启用日期", "缺少启用日期", raw_row))
        if eff_from and eff_to and eff_from > eff_to:
            problems.append(RowIssue(idx, "error", "启用日期", "启用日期晚于停用日期", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        key = (code, eff_from.isoformat())
        if key in seen:
            report.issues.append(RowIssue(idx, "error", "duplicate",
                                          f"规则号 {code} 的同一启用日重复", raw_row))
            report.invalid += 1
            continue
        seen.add(key)
        exists = session.scalars(
            select(RuleCodeRegistry).where(
                RuleCodeRegistry.code == code,
                RuleCodeRegistry.effective_from == eff_from,
            )
        ).first()
        fields = {
            "official_no": row.get("official_no") or None,
            "source": row.get("source") or None,
            "effective_to": eff_to,
            "note": row.get("note") or None,
        }
        if exists is None:
            session.add(RuleCodeRegistry(code=code, effective_from=eff_from, **fields))
            report.inserted += 1
        else:
            for name, value in fields.items():
                setattr(exists, name, value)
            report.updated += 1
    session.flush()
    return report


def ensure_registered(
    session: Session,
    code: str,
    *,
    official_no: str | None = None,
    source: str | None = None,
    effective_from: date | None = None,
) -> dict[str, Any]:
    """确保规则号在注册表里有登记（幂等）。

    注册表是 code → 台账号的时点映射。台账里发布了、注册表里没有 →
    影子运行会把命中判成"无依据线索"（R11-S-3'）。
    """
    exists = session.scalars(
        select(RuleCodeRegistry).where(RuleCodeRegistry.code == code)
    ).first()
    if exists is not None:
        return {"ok": True, "created": False, "code": code}
    session.add(RuleCodeRegistry(
        code=code,
        official_no=official_no or code,
        source=source,
        effective_from=effective_from or date.today(),
    ))
    session.flush()
    return {"ok": True, "created": True, "code": code}


def registered_codes(session: Session, day: date | None = None) -> set[str]:
    """注册表里（当前）可解析的规则号。"""
    day = day or date.today()
    rows = session.scalars(select(RuleCodeRegistry)).all()
    return {
        row.code for row in rows
        if row.effective_from <= day and (row.effective_to is None or row.effective_to >= day)
    }


def resolve_rule_code(session: Session, code: str, day: date | None = None) -> dict[str, Any] | None:
    """按时点解析 code 对应的台账号（历史卷宗回放用）。"""
    day = day or date.today()
    rows = session.scalars(
        select(RuleCodeRegistry).where(RuleCodeRegistry.code == code)
        .order_by(RuleCodeRegistry.effective_from.desc())
    ).all()
    for row in rows:
        if row.effective_from <= day and (row.effective_to is None or row.effective_to >= day):
            return {
                "code": row.code,
                "official_no": row.official_no,
                "source": row.source,
                "effective_from": row.effective_from.isoformat(),
                "effective_to": row.effective_to.isoformat() if row.effective_to else None,
            }
    return None


def code_constants() -> dict[str, str]:
    """代码里正在使用的规则号（用于比对注册表是否漏登记）。"""
    from .. import codes as registry

    return {
        name: value for name, value in vars(registry).items()
        if name.startswith("RULE_") and isinstance(value, str)
    }


def unregistered_codes(session: Session, day: date | None = None) -> list[str]:
    """代码在用、但注册表里查不到的规则号（历史依据编号悬空）。"""
    known = registered_codes(session, day)
    return sorted(code for code in code_constants().values() if code not in known)
