"""接口凭据（增量 1.20 补齐，R10-B7）。

**为什么必须有这一层**：接口身份此前只凭 `X-Actor` 明文头查资格表 ——
任何人冒用已登记名（例如"李医保"）就能签 cost / drug，
费用侧与用药侧的结论都可被代签。这不是"权限模型还没接真实账户体系"
的托辞，而是**当前就能被冒名**的缺陷。

本模块提供最小可用的凭据机制：

  · 令牌只存 **sha256 哈希**，库里泄露也拿不到可用令牌；
  · 令牌与账户一一对应：令牌解析出的账户就是调用方身份，
    不接受调用方自报身份（`X-Actor` 与令牌不符直接 403）；
  · 令牌可设生效区间、可吊销；
  · 角色仍然只来自**签核资格表**（服务端解析），凭据不携带角色。

生产接入真实账户体系（OIDC / 统一认证）时，只需把
`resolve_credential()` 换成对 IdP 的校验，上层接口不用改。
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .catalog.importer import ImportReport, RowIssue, _parse_date, read_rows
from .models import ApiCredential

CREDENTIAL_FIELDS = ("账户", "令牌", "标签", "生效日期", "失效日期")


def import_credentials(path: str | Path, session: Session) -> ImportReport:
    """导入接口凭据（账户 ↔ 令牌）。

    只用于**试点与演示**：令牌明文出现在种子文件里。
    生产环境请用 `medgate register-credential` 逐个签发，不要把令牌放进仓库。
    """
    report = ImportReport(source=str(path))
    for idx, raw_row in read_rows(path):
        report.total_rows += 1
        row: dict[str, Any] = {}
        for key, value in raw_row.items():
            name = str(key).strip()
            if name not in CREDENTIAL_FIELDS:
                continue
            row[name] = "" if value is None else str(value).strip()
        actor = row.get("账户") or ""
        token = row.get("令牌") or ""
        problems: list[RowIssue] = []
        if not actor:
            problems.append(RowIssue(idx, "error", "账户", "缺少账户", raw_row))
        if not token:
            problems.append(RowIssue(idx, "error", "令牌", "缺少令牌", raw_row))
        eff_from = _parse_date(row.get("生效日期") or "")
        eff_to = _parse_date(row.get("失效日期") or "")
        if row.get("生效日期") and eff_from is None:
            problems.append(RowIssue(idx, "error", "生效日期",
                                     f"生效日期无法解析：{row.get('生效日期')!r}", raw_row))
        if row.get("失效日期") and eff_to is None:
            problems.append(RowIssue(idx, "error", "失效日期",
                                     f"失效日期无法解析：{row.get('失效日期')!r}", raw_row))
        report.issues.extend(problems)
        if any(p.level == "error" for p in problems):
            report.invalid += 1
            continue
        result = register_credential(
            session, actor, token, label=row.get("标签") or None,
            effective_from=eff_from, effective_to=eff_to,
        )
        if result.get("ok"):
            report.inserted += 1
        elif "已被登记" in str(result.get("reason")):
            report.updated += 1
        else:
            report.issues.append(RowIssue(
                idx, "error", "令牌", str(result.get("reason")), raw_row))
            report.invalid += 1
    session.flush()
    return report


# 自定令牌的最小长度（R11-S-10'）：sha256 无盐，短令牌能被字典秒级还原。
MIN_TOKEN_LENGTH = 20


def hash_token(token: str) -> str:
    """令牌 → sha256 十六进制（库里不存明文）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token() -> str:
    """生成一个可用令牌（URL 安全字符）。"""
    return secrets.token_urlsafe(24)


def register_credential(
    session: Session,
    actor: str,
    token: str,
    *,
    label: str | None = None,
    effective_from: date | None = None,
    effective_to: date | None = None,
) -> dict[str, Any]:
    """给账户登记一枚令牌（同名账户可有多枚，便于轮换）。

    **长度校验在库层**（R12-S-9''）：此前只有 CLI 的 `_cmd_register_credential`
    检查长度，库层 `register_credential` 不检查 —— 于是短令牌（可被字典秒级还原）
    照样能登记成功，CLI 的红线形同虚设。现在库层自己把关。
    """
    if not actor or not token:
        return {"ok": False, "reason": "账户与令牌都不得为空"}
    if len(token) < MIN_TOKEN_LENGTH:
        return {"ok": False, "reason": (
            f"令牌至少 {MIN_TOKEN_LENGTH} 个字符（短令牌可被字典秒级还原）")}
    token_hash = hash_token(token)
    exists = session.scalars(
        select(ApiCredential).where(ApiCredential.token_hash == token_hash)
    ).first()
    if exists is not None:
        return {"ok": False, "reason": "该令牌已被登记，换一枚新的"}
    row = ApiCredential(
        actor=actor, token_hash=token_hash, label=label,
        effective_from=effective_from, effective_to=effective_to, active=True,
    )
    session.add(row)
    session.flush()
    return {"ok": True, "id": row.id, "actor": actor, "label": label}


def resolve_credential(
    session: Session,
    token: str,
    *,
    day: date | None = None,
) -> ApiCredential | None:
    """按令牌解析账户。令牌无效 / 停用 / 过期一律返回 None。"""
    if not token:
        return None
    day = day or date.today()
    row = session.scalars(
        select(ApiCredential).where(ApiCredential.token_hash == hash_token(token))
    ).first()
    if row is None or not row.active:
        return None
    if row.effective_from is not None and row.effective_from > day:
        return None
    if row.effective_to is not None and row.effective_to < day:
        return None
    return row


def revoke_credentials(session: Session, actor: str) -> int:
    """吊销某账户的全部令牌（返回吊销条数）。"""
    rows = session.scalars(
        select(ApiCredential).where(ApiCredential.actor == actor)
    ).all()
    for row in rows:
        row.active = False
    session.flush()
    return len(rows)
