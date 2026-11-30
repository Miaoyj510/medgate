"""目录确定性查询（增量 1.4）。

对应 PRD FR-CAT-01/02/06/07 与 9.2.2 的 CatalogQuery 契约：

  · **确定性查询**：通用名 + 剂型规格的精确匹配与条件过滤，**不进向量库**（FR-CAT-02）；
  · **候选集而非择一**：规格对不上时返回候选集，交人工确认（FR-CAT-06）；
  · **按用途取字段**：EXISTENCE / REIMBURSEMENT_SCOPE / LIMIT_PRICE / CLASS 各自取用，
    防止跨语义取用（目录回答"付不付"，不回答"能不能用"）；
  · **版本绑定**：只查 version_key 解析出的那一个目录版本，跨版本不混用（NFR-03）；
  · **未判定显式化**：查不到、规格不明、限价不公开、价格版本缺失，都输出未判定原因，
    不猜、不静默当作"没有问题"。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import CatalogAlias, CatalogEntry, PriceStandard
from .version import VersionBlockedError, VersionKey

# 用途（决定返回哪些字段，防止跨语义取用）
PURPOSE_EXISTENCE = "EXISTENCE"                  # 只看"在不在目录里"
PURPOSE_REIMBURSEMENT_SCOPE = "REIMBURSEMENT_SCOPE"  # 限定支付范围
PURPOSE_LIMIT_PRICE = "LIMIT_PRICE"              # 限价（以 price_standard 为准）
PURPOSE_CLASS = "CLASS"                          # 甲乙类标识
PURPOSES = (PURPOSE_EXISTENCE, PURPOSE_REIMBURSEMENT_SCOPE, PURPOSE_LIMIT_PRICE, PURPOSE_CLASS)

# 命中方式
MATCH_EXACT = "exact"            # 通用名 + 剂型 + 规格 全中
MATCH_CANDIDATE = "candidate"    # 通用名对上了，剂型/规格对不上 → 候选集
MATCH_NOT_FOUND = "not_found"    # 目录里没有这个通用名


@dataclass(frozen=True)
class CatalogMatch:
    """一条目录命中。"""

    entry: CatalogEntry
    match_type: str
    matched_on: str
    alias_type: str | None = None
    alias_name: str | None = None

    @property
    def via_alias(self) -> str | None:
        """经由别名归一命中时记录原始名称。"""
        return self.alias_name

    def to_dict(self) -> dict[str, Any]:
        return {
            "generic_name": self.entry.generic_name,
            "dosage_form": self.entry.dosage_form,
            "spec": self.entry.spec,
            "class_flag": self.entry.class_flag,
            "catalog_version": self.entry.catalog_version,
            "match_type": self.match_type,
            "matched_on": self.matched_on,
            "via_alias": f"{self.alias_type}:{self.alias_name}" if self.alias_name else None,
            "source_ref": self.entry.source_ref,
        }


@dataclass(frozen=True)
class CatalogQueryResult:
    """查询结果：命中集 + 候选集 + 命中方式 + 未判定原因。"""

    purpose: str
    query_name: str
    match_type: str
    entries: tuple[CatalogMatch, ...] = ()
    candidates: tuple[CatalogMatch, ...] = ()
    undetermined_reason: str | None = None
    limit_price: str | None = None
    limit_price_state: str | None = None     # known / not_public / no_price_version
    restriction_text: str | None = None
    version_key: VersionKey | None = None

    @property
    def found(self) -> bool:
        return self.match_type == MATCH_EXACT and bool(self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "purpose": self.purpose,
            "query_name": self.query_name,
            "match_type": self.match_type,
            "found": self.found,
            "entries": [e.to_dict() for e in self.entries],
            "candidates": [c.to_dict() for c in self.candidates],
            "undetermined_reason": self.undetermined_reason,
            "limit_price": self.limit_price,
            "limit_price_state": self.limit_price_state,
            "restriction_text": self.restriction_text,
            "version_key": self.version_key.to_dict() if self.version_key else None,
        }


def resolve_alias(session: Session, name: str) -> tuple[str | None, str | None, str | None]:
    """名称归一：把院内名/商品名映射到 (通用名, 剂型, 规格)。

    映射不唯一时返回第一个主用映射并把候选交给调用方；映射不到返回 (None, None, None)。
    """
    rows = session.scalars(
        select(CatalogAlias).where(CatalogAlias.alias_name == name).order_by(CatalogAlias.id)
    ).all()
    if not rows:
        return None, None, None
    primary = next((r for r in rows if r.alias_type in ("通用名", "商品名", "院内名")), rows[0])
    return primary.generic_name, primary.dosage_form, primary.spec


def query_catalog(
    session: Session,
    *,
    name: str,
    spec: str | None = None,
    purpose: str = PURPOSE_EXISTENCE,
    version_key: VersionKey,
    allow_alias: bool = True,
) -> CatalogQueryResult:
    """目录确定性查询。

    只在 version_key 解析出的目录版本内检索；跨版本不混用。
    """
    if purpose not in PURPOSES:
        raise ValueError(f"未知的查询用途：{purpose}")
    if not version_key.resolved:
        # 版本未唯一解析时**不得继续查询**（否则会静默返回"目录里没有"，
        # 把"版本不确定"伪装成"药品不存在"，直接破坏 HB-1）
        raise VersionBlockedError(
            version_key.blocked_reason or "版本无法解析", version_key.catalog_candidates
        )

    catalog_version = version_key.catalog_version
    query_name = (name or "").strip()
    alias_used: tuple[str, str | None] | None = None
    dosage_form: str | None = None

    entries = _entries_of(session, catalog_version, query_name)
    if not entries and allow_alias:
        generic, form, alias_spec = resolve_alias(session, query_name)
        if generic:
            entries = _entries_of(session, catalog_version, generic)
            if entries:
                alias_used = (query_name, alias_spec)
                query_name = generic
                dosage_form = form
                if spec is None and alias_spec:
                    spec = alias_spec

    # 1) 精确命中：通用名 + 剂型 + 规格
    exact: list[CatalogEntry] = []
    candidates: list[CatalogEntry] = []
    for entry in entries:
        if spec and entry.spec == spec:
            if dosage_form is None or entry.dosage_form == dosage_form:
                exact.append(entry)
            else:
                candidates.append(entry)
        else:
            candidates.append(entry)

    if exact:
        match_type = MATCH_EXACT
        matched = exact
        reason = None
    elif not spec and len(candidates) == 1:
        # 未提供规格，但该通用名在当前目录版本下唯一 → 命中（依据唯一性，不靠猜）
        match_type = MATCH_EXACT
        matched = candidates
        reason = None
    elif candidates:
        match_type = MATCH_CANDIDATE
        matched = []
        reason = "通用名命中但剂型/规格未唯一确定，已返回候选集，需人工确认（不得自动择一）"
    else:
        match_type = MATCH_NOT_FOUND
        matched = []
        reason = f"目录版本 {catalog_version} 中不存在通用名「{query_name}」"

    result = CatalogQueryResult(
        purpose=purpose,
        query_name=query_name,
        match_type=match_type,
        entries=tuple(
            CatalogMatch(e, MATCH_EXACT,
                        "通用名+剂型+规格" if spec else "通用名（该版本下唯一）",
                        alias_used[0] if alias_used else None,
                        alias_used[0] if alias_used else None)
            for e in matched
        ),
        candidates=tuple(
            CatalogMatch(e, MATCH_CANDIDATE, "通用名", alias_used[0] if alias_used else None,
                        alias_used[0] if alias_used else None)
            for e in candidates
        ),
        undetermined_reason=reason,
        version_key=version_key,
    )

    if purpose == PURPOSE_REIMBURSEMENT_SCOPE and matched:
        result = _with_restriction(result, matched[0])
    elif purpose == PURPOSE_LIMIT_PRICE and matched:
        result = _with_limit_price(session, result, matched[0], version_key)

    return result


def _entries_of(session: Session, catalog_version: str | None, generic_name: str) -> list[CatalogEntry]:
    if not catalog_version or not generic_name:
        return []
    stmt = select(CatalogEntry).where(
        CatalogEntry.catalog_version == catalog_version,
        CatalogEntry.generic_name == generic_name,
    )
    return list(session.scalars(stmt).all())


def _with_restriction(result: CatalogQueryResult, entry: CatalogEntry) -> CatalogQueryResult:
    return CatalogQueryResult(
        purpose=result.purpose,
        query_name=result.query_name,
        match_type=result.match_type,
        entries=result.entries,
        candidates=result.candidates,
        undetermined_reason=result.undetermined_reason,
        restriction_text=entry.restriction_text,
        version_key=result.version_key,
    )


def _with_limit_price(
    session: Session,
    result: CatalogQueryResult,
    entry: CatalogEntry,
    version_key: VersionKey,
) -> CatalogQueryResult:
    """限价取自 price_standard（Q1 裁决：目录条目上的 limit_price 只是导入暂存位）。

    三种状态：
      known       —— 取到该条目在该价格版本/属地的限价
      not_public  —— 目录限价不公开 → 输出「限价不可判定」，不估算
      no_price_version —— 没有匹配的价格版本 → 同样不可判定（属降级，不阻断）
    """
    price_version = version_key.price_version
    regions = [version_key.province, version_key.region, "CN"]
    stmt = select(PriceStandard).where(
        PriceStandard.catalog_entry_id == entry.id,
        PriceStandard.region_code.in_(regions),
    )
    if price_version:
        stmt = stmt.where(PriceStandard.price_version == price_version)
    rows = list(session.scalars(stmt).all())

    if not entry.price_public:
        # 目录明确不公开限价 → 无论有没有价格版本行，都只能判「限价不可判定」
        state = "not_public"
        reason = "目录限价不公开，限价不可判定（不估算）"
        price = None
    elif not rows:
        state = "no_price_version"
        reason = "未匹配到适用的价格版本，限价不可判定（降级，不阻断）"
        price = None
    else:
        state = "known"
        reason = None
        price = str(rows[0].limit_price) if rows[0].limit_price is not None else None
        if price is None:
            state = "no_price_version"
            reason = "价格版本缺少限价数值，限价不可判定"

    return CatalogQueryResult(
        purpose=result.purpose,
        query_name=result.query_name,
        match_type=result.match_type,
        entries=result.entries,
        candidates=result.candidates,
        undetermined_reason=reason,
        limit_price=price,
        limit_price_state=state,
        version_key=version_key,
    )
