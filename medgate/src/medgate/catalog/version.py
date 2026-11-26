"""版本键解析：省份 × 就诊日期 × 年度（PRD 9.6）。

这是整个系统里唯一允许判定「用哪一版规则/目录/价格」的地方。
解析不唯一或无适用版本时**硬阻断**（HB-1），不得「取最新」兜底——
版本错用率是零容忍硬指标（NFR-03）。

三个轴：
  · 省份（含统筹区）→ 决定地方结算规则、地方增补规则、省定价格
  · 就诊日期       → 决定目录版本、价格版本、规则生效区间
  · 年度           → 目录 / 编码 / 价格 / 分组各自的版本号
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import distinct, select
from sqlalchemy.orm import Session

from ..models import CatalogEntry, CodeMapping, PriceStandard


class VersionBlockedError(Exception):
    """版本无法唯一解析（HB-1 硬阻断）。

    携带结构化原因，供受理流程与界面展示；**不允许降级放行**。
    """

    def __init__(self, reason: str, candidates: tuple[str, ...] = ()):
        super().__init__(reason)
        self.reason = reason
        self.candidates = candidates


@dataclass(frozen=True)
class VersionKey:
    """一次业务件所绑定的版本快照。"""

    province: str
    region: str
    service_date: date
    catalog_version: str | None = None
    catalog_candidates: tuple[str, ...] = ()
    code_version: str | None = None
    price_version: str | None = None
    price_regions: tuple[str, ...] = ()
    grouping_version: str | None = None
    resolved: bool = False
    blocked_reason: str | None = None
    degraded_flags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def version_triple(self) -> str:
        """版本三元组：生效起 ~ 生效止 @ 版本号（写入线索证据链）。"""
        if not self.catalog_version:
            return "UNRESOLVED"
        return f"{self.service_date.isoformat()}~{self.service_date.isoformat()}@{self.catalog_version}"

    def to_dict(self) -> dict[str, object]:
        return {
            "province": self.province,
            "region": self.region,
            "service_date": self.service_date.isoformat(),
            "catalog_version": self.catalog_version,
            "catalog_candidates": list(self.catalog_candidates),
            "code_version": self.code_version,
            "price_version": self.price_version,
            "price_regions": list(self.price_regions),
            "grouping_version": self.grouping_version,
            "resolved": self.resolved,
            "blocked_reason": self.blocked_reason,
            "degraded_flags": list(self.degraded_flags),
            "version_triple": self.version_triple,
        }


def parse_region(region: str) -> tuple[str, str]:
    """把「省份-统筹区」拆成两段；没有分隔符时整体视为省份。"""
    text = (region or "").strip()
    if "-" in text or "－" in text:
        province, _, city = text.replace("－", "-").partition("-")
        return province.strip(), city.strip() or province.strip()
    return text, text


def _to_date(value: date | str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"就诊日期无法解析：{value!r}")


def resolve_version_key(
    session: Session,
    region: str,
    service_date: date | str,
) -> VersionKey:
    """解析版本键。

    目录版本必须唯一：0 个候选（该日期无生效目录）与多个候选（换版过渡期）
    都是 **HB-1 硬阻断**。价格版本缺失只标降级（限价判定降为不可判定，不阻断整件）。
    """
    province, city = parse_region(region)
    day = _to_date(service_date)

    candidates = tuple(
        sorted(
            session.scalars(
                select(distinct(CatalogEntry.catalog_version)).where(
                    CatalogEntry.effective_from <= day,
                    CatalogEntry.effective_to >= day,
                )
            ).all()
        )
    )

    degraded: list[str] = []

    catalog_version: str | None = None
    blocked_reason: str | None = None
    if not candidates:
        blocked_reason = f"就诊日期 {day.isoformat()} 没有任何生效的医保目录版本"
    elif len(candidates) > 1:
        blocked_reason = f"目录版本不唯一：{'、'.join(candidates)}（换版过渡期或数据重叠）"
    else:
        catalog_version = candidates[0]

    code_version = _resolve_code_version(session, day)
    if code_version is None:
        degraded.append("编码库版本缺失")

    price_version, price_regions = _resolve_price_version(session, day, province, city)
    if price_version is None:
        degraded.append("价格版本缺失：限价判定将降级为不可判定")

    degraded.append("DRG/DIP 分组版本尚未接入（住院侧分组一致性判定不可用）")

    return VersionKey(
        province=province,
        region=city,
        service_date=day,
        catalog_version=catalog_version,
        catalog_candidates=candidates,
        code_version=code_version,
        price_version=price_version,
        price_regions=price_regions,
        grouping_version=None,
        resolved=blocked_reason is None,
        blocked_reason=blocked_reason,
        degraded_flags=tuple(degraded),
    )


def _resolve_code_version(session: Session, day: date) -> str | None:
    """编码库版本：月度更新，取就诊日期当时生效的最新一版。"""
    rows = session.execute(
        select(distinct(CodeMapping.effective_from))
        .where(CodeMapping.effective_from <= day)
        .order_by(CodeMapping.effective_from.desc())
        .limit(1)
    ).all()
    if not rows:
        return None
    return str(rows[0][0])


def _resolve_price_version(
    session: Session, day: date, province: str, city: str
) -> tuple[str | None, tuple[str, ...]]:
    """价格版本：按省份或统筹区取；找不到则返回空（限价判定降级为不可判定）。"""
    rows = session.execute(
        select(PriceStandard.price_version, PriceStandard.region_code)
        .join(CatalogEntry, CatalogEntry.id == PriceStandard.catalog_entry_id)
        .where(
            CatalogEntry.effective_from <= day,
            CatalogEntry.effective_to >= day,
            PriceStandard.region_code.in_([province, city, "CN"]),
        )
    ).all()
    if not rows:
        return None, ()
    versions = {row[0] for row in rows}
    regions = {row[1] for row in rows}
    return (sorted(versions)[-1] if len(versions) == 1 else None, tuple(sorted(regions)))


def assert_resolved(key: VersionKey) -> VersionKey:
    """版本不可唯一解析时抛 HB-1 异常（受理入口调用）。"""
    if not key.resolved:
        raise VersionBlockedError(key.blocked_reason or "版本无法解析", key.catalog_candidates)
    return key
