"""版本键解析：省份 × 就诊日期 × 年度（PRD 9.6）。

这是整个系统里唯一允许判定「用哪一版规则/目录/价格」的地方。
解析不唯一或无适用版本时**硬阻断**（HB-1），不得「取最新」兜底——
版本错用率是零容忍硬指标（NFR-03）。

三个轴：
  · 省份（含统筹区）→ 属地价格与地方规则
  · 就诊日期       → 目录 / 价格 / 编码各自的有效区间
  · 年度（版本号） → 目录版本、编码库版本、价格版本

**目录版本的权威来源是版本登记表 `catalog_version`**（增量 1.3 评审 R2-B3）：
候选版本不能从「已入库条目」反推——新版本没导进来时，反推会把旧版本判成唯一
版本并静默放行错版。登记了但条目数为 0 的版本同样阻断（导入失败必须被看见）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from sqlalchemy import distinct, or_, select
from sqlalchemy.orm import Session

from ..models import CatalogEntry, CatalogVersion, CodeMapping, PriceStandard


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
    catalog_effective_from: date | None = None
    catalog_effective_to: date | None = None
    code_version: str | None = None
    code_versions: tuple[tuple[str, str], ...] = ()
    price_version: str | None = None
    price_regions: tuple[str, ...] = ()
    grouping_version: str | None = None
    resolved: bool = False
    blocked_reason: str | None = None
    degraded_flags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def version_triple(self) -> str:
        """版本三元组：`目录版本生效起~目录版本生效止@目录版本号`。

        两个日期取**目录版本自身的有效区间**（不是就诊日期）：条目窗口被后续导入
        更新后，三元组必须能看出变化，否则回放时发现不了版本漂移（R2-S6）。
        """
        if not self.catalog_version:
            return "UNRESOLVED"
        start = self.catalog_effective_from.isoformat() if self.catalog_effective_from else "?"
        end = self.catalog_effective_to.isoformat() if self.catalog_effective_to else "?"
        return f"{start}~{end}@{self.catalog_version}"

    def to_dict(self) -> dict[str, object]:
        return {
            "province": self.province,
            "region": self.region,
            "service_date": self.service_date.isoformat(),
            "catalog_version": self.catalog_version,
            "catalog_candidates": list(self.catalog_candidates),
            "catalog_effective_from": self.catalog_effective_from.isoformat()
            if self.catalog_effective_from else None,
            "catalog_effective_to": self.catalog_effective_to.isoformat()
            if self.catalog_effective_to else None,
            "code_version": self.code_version,
            "code_versions": [list(x) for x in self.code_versions],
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


def parse_service_date(value: date | str) -> date:
    """解析就诊日期（对外公开，供接口层做 422 校验）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日",
                "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"就诊日期无法解析：{value!r}")


# 兼容旧名（内部沿用 _to_date）
_to_date = parse_service_date


def _region_priority(region_code: str, province: str, city: str) -> int:
    """属地优先级：统筹区 > 省份 > CN。"""
    if region_code == city and city:
        return 2
    if region_code == province and province:
        return 1
    if region_code == "CN":
        return 0
    return -1


def resolve_version_key(
    session: Session,
    region: str,
    service_date: date | str,
) -> VersionKey:
    """解析版本键。

    目录版本必须唯一：0 个候选（该日期无生效版本）、多个候选（换版过渡期或数据重叠）、
    以及"版本在册但条目数为 0"（导入失败）都是 **HB-1 硬阻断**。
    价格版本缺失/多义只标降级（限价判定转为不可判定，不阻断整件）。
    """
    province, city = parse_region(region)
    day = _to_date(service_date)

    degraded: list[str] = []

    catalog_version, candidates, reason, cat_from, cat_to = _resolve_catalog_version(session, day)
    code_version, code_versions = _resolve_code_versions(session, day)
    if not code_versions:
        degraded.append("编码库版本缺失")
    price_version, price_regions, price_ambiguous = _resolve_price_version(
        session, day, province, city
    )
    if price_version is None:
        degraded.append(
            "价格版本多义：同一属地同日命中多个价格版本" if price_ambiguous
            else "价格版本缺失：限价判定将降级为不可判定"
        )
    degraded.append("DRG/DIP 分组版本尚未接入（住院侧分组一致性判定不可用）")

    return VersionKey(
        province=province,
        region=city,
        service_date=day,
        catalog_version=catalog_version,
        catalog_candidates=candidates,
        catalog_effective_from=cat_from,
        catalog_effective_to=cat_to,
        code_version=code_version,
        code_versions=code_versions,
        price_version=price_version,
        price_regions=price_regions,
        grouping_version=None,
        resolved=reason is None,
        blocked_reason=reason,
        degraded_flags=tuple(degraded),
    )


def _resolve_catalog_version(
    session: Session, day: date
) -> tuple[str | None, tuple[str, ...], str | None, date | None, date | None]:
    """目录版本：以版本登记表为权威，并交叉核对条目里出现的版本。"""
    registered = {
        v.catalog_version: v
        for v in session.scalars(select(CatalogVersion)).all()
    }
    from_registry = tuple(sorted(
        v.catalog_version for v in registered.values()
        if v.effective_from <= day <= v.effective_to
    ))
    from_entries = tuple(sorted(set(
        session.scalars(
            select(distinct(CatalogEntry.catalog_version)).where(
                CatalogEntry.effective_from <= day,
                CatalogEntry.effective_to >= day,
            )
        ).all()
    )))
    candidates = tuple(sorted(set(from_registry) | set(from_entries)))

    if not candidates:
        return None, (), f"就诊日期 {day.isoformat()} 没有任何生效的医保目录版本", None, None
    if len(candidates) > 1:
        return None, candidates, (
            f"目录版本不唯一：{'、'.join(candidates)}（换版过渡期或数据重叠）"
        ), None, None

    version = candidates[0]
    row = registered.get(version)
    if row is None:
        return version, candidates, (
            f"目录版本 {version} 未登记在版本登记表中，版本事实不可核验（请重新导入该版本）"
        ), None, None
    if row.entry_count <= 0:
        return None, candidates, (
            f"目录版本 {version} 已登记但条目数为 0（导入未成功），不得放行"
        ), row.effective_from, row.effective_to
    return version, candidates, None, row.effective_from, row.effective_to


def _resolve_code_versions(session: Session, day: date) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    """编码库版本：**按编码体系分别取版**，且必须落在有效区间内。

    五大编码库（药品分类与代码 / 医用耗材 / ICD-10 / ICD-9-CM3 / 医疗服务项目）
    月度更新且各自独立，不能拿一个日期当"编码版本"（R2-B4）。
    """
    rows = session.execute(
        select(CodeMapping.code_system, CodeMapping.effective_from, CodeMapping.effective_to)
    ).all()
    best: dict[str, date] = {}
    for code_system, eff_from, eff_to in rows:
        if eff_from > day:
            continue
        if eff_to is not None and eff_to < day:
            continue          # 已过期：不能当作现行版本
        if code_system not in best or eff_from > best[code_system]:
            best[code_system] = eff_from
    versions = tuple(sorted((k, v.isoformat()) for k, v in best.items()))
    summary = max(best.values(), default=None)
    return (summary.isoformat() if summary else None), versions


def _resolve_price_version(
    session: Session, day: date, province: str, city: str
) -> tuple[str | None, tuple[str, ...], bool]:
    """价格版本：按**价格行自身的生效区间**过滤，并按属地优先级排序。

    返回 (版本号, 属地集合, 是否多义)。多义（同一优先级命中多个版本）时返回
    None —— 不得随便取一条（R2-B2 / R3-B2）。
    """
    rows = session.execute(
        select(PriceStandard, CatalogEntry)
        .join(CatalogEntry, CatalogEntry.id == PriceStandard.catalog_entry_id)
        .where(
            CatalogEntry.effective_from <= day,
            CatalogEntry.effective_to >= day,
            PriceStandard.effective_from <= day,
            or_(PriceStandard.effective_to.is_(None), PriceStandard.effective_to >= day),
        )
    ).all()
    if not rows:
        return None, (), False

    scored = []
    for std, entry in rows:
        prio = _region_priority(std.region_code, province, city)
        if prio < 0:
            continue
        scored.append((prio, std.effective_from or date.min, std.price_version,
                       std.region_code))
    if not scored:
        return None, (), False

    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    top_prio = scored[0][0]
    top = [x for x in scored if x[0] == top_prio]
    versions = {x[2] for x in top}
    regions = tuple(sorted({x[3] for x in scored}))
    if len(versions) > 1:
        return None, regions, True
    return scored[0][2], regions, False


def canonical_region_codes(key: VersionKey) -> tuple[str, ...]:
    """属地优先级顺序：**统筹区 > 省 > CN**。

    此前同一规则有三处实现（version.py / query.py / price.py），且顺序互相不一致，
    导致"同一目录条目在两条路径上给出不同限价"（R4-B1）。现在只留这一份。
    """
    out: list[str] = []
    for code in (key.region, key.province, "CN"):
        if code and code not in out:
            out.append(code)
    return tuple(out)


def pick_price_standard(
    session: Session,
    entry,
    *,
    price_version: str | None,
    region_codes: tuple[str, ...],
    day: date,
    catalog_version: str | None = None,
) -> tuple[object | None, bool]:
    """挑出唯一适用的价格标准行。

    规则：价格版本一致 + 行自身生效区间覆盖就诊日期 + 属地优先级（region_codes 顺序）。
    返回 (价格标准行 | None, 是否多义)。**不得随意取第一条**。

    `catalog_version` 缺省时取**条目自身的目录版本**（R5-S11）：此前形参可选，
    不传就等于不加目录版本过滤，跨目录版本取价——而 entry 自己就带着
    catalog_version，正确值不需要调用方提供。
    """
    stmt = select(PriceStandard).where(
        PriceStandard.catalog_entry_id == entry.id,
        PriceStandard.effective_from <= day,
        or_(PriceStandard.effective_to.is_(None), PriceStandard.effective_to >= day),
    )
    if price_version:
        stmt = stmt.where(PriceStandard.price_version == price_version)
    version_to_match = catalog_version or getattr(entry, "catalog_version", None)
    if version_to_match:
        # 目录版本与价格版本必须相配：2026 版目录配 2025Q4 价格是最常见的错配（R4-Q5）
        stmt = stmt.where(PriceStandard.catalog_version == version_to_match)
    if region_codes:
        stmt = stmt.where(PriceStandard.region_code.in_(region_codes))
    rows = list(session.scalars(stmt).all())
    if not rows:
        return None, False

    def prio(region_code: str) -> int:
        # region_codes 的顺序即优先级（第一个最高），数值越大越优先
        if region_code in region_codes:
            return len(region_codes) - region_codes.index(region_code)
        return -1

    scored = sorted(((prio(r.region_code), r) for r in rows), key=lambda x: x[0], reverse=True)
    top_priority = scored[0][0]
    top = [std for p, std in scored if p == top_priority]
    if len(top) > 1:
        return None, True
    return top[0], False


def assert_resolved(key: VersionKey) -> VersionKey:
    """版本不可唯一解析时抛 HB-1 异常（受理入口与各判定模块都要调用）。"""
    if not key.resolved:
        raise VersionBlockedError(key.blocked_reason or "版本无法解析", key.catalog_candidates)
    return key
