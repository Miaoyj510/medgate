"""限价判定（增量 1.7）。

对应 PRD FR-COST-03 / HB-2：费用单价与目录支付标准比较。

**八种状态，只有一���能出"超限"结论**：

  compliant         价格 ≤ 支付标准              → 无线索
  over_limit        价格 > 支付标准              → 「限价不符」线索
  not_public        目录限价不公开              → 受控未判定（HB-2，不阻断整件）
  no_price_version  没有适用的价格版本          → 降级未判定
  unit_unknown      计价单位缺失                → 不可比，未判定
  unit_mismatch     计价单位不一致（盒 vs 片）  → 不可比，未判定
  spec_mismatch     规格不一致                  → 不可比，未判定
  missing_price     费用明细没有单价            → 要素缺失，未判定

unit_mismatch / spec_mismatch 这两条是刻意的：医保目录的支付标准通常挂在
最小规格单位上（「0.35 元/粒」），而费用明细可能记整盒价。直接比单价会把
"盒价 vs 粒价"误判成超限——这类误判会直接变成对医师的不当提示。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import CatalogEntry, PriceStandard

PRICE_COMPLIANT = "compliant"
PRICE_OVER_LIMIT = "over_limit"
PRICE_NOT_PUBLIC = "not_public"
PRICE_NO_PRICE_VERSION = "no_price_version"
PRICE_UNIT_UNKNOWN = "unit_unknown"
PRICE_UNIT_MISMATCH = "unit_mismatch"
PRICE_SPEC_MISMATCH = "spec_mismatch"
PRICE_MISSING_PRICE = "missing_price"
PRICE_AMBIGUOUS = "ambiguous"

CATEGORY_LIMIT = "限价不符"
RULE_LIMIT = "COST-LIMIT-003"


@dataclass(frozen=True)
class PriceEvaluation:
    """限价判定结果。"""

    state: str
    limit_price: Decimal | None = None
    line_price: Decimal | None = None
    unit: str | None = None
    price_version: str | None = None
    reason: str | None = None
    clue: dict[str, Any] | None = None

    @property
    def determined(self) -> bool:
        return self.state in (PRICE_COMPLIANT, PRICE_OVER_LIMIT)

    @property
    def undetermined(self) -> bool:
        """受控未判定：限价不可得或不可比（HB-2）。"""
        return self.state in (
            PRICE_NOT_PUBLIC,
            PRICE_NO_PRICE_VERSION,
            PRICE_UNIT_UNKNOWN,
            PRICE_UNIT_MISMATCH,
            PRICE_SPEC_MISMATCH,
            PRICE_MISSING_PRICE,
            PRICE_AMBIGUOUS,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "limit_price": str(self.limit_price) if self.limit_price is not None else None,
            "line_price": str(self.line_price) if self.line_price is not None else None,
            "unit": self.unit,
            "price_version": self.price_version,
            "reason": self.reason,
            "clue": self.clue,
        }


def _priority(region_code: str, region_codes: tuple[str, ...]) -> int:
    """属地优先级：region_codes 的顺序即优先级（统筹区 > 省 > CN）。"""
    try:
        return len(region_codes) - region_codes.index(region_code)
    except ValueError:
        return -1


def _to_decimal(value: Any) -> Decimal | None:
    """明细单价 → Decimal，**不做四舍五入**。

    存储侧（price_standard.limit_price）是 Numeric(12,4)，但明细单价要保留原值参与
    比较：若这里也量化到 4 位，"0.42000001"会被抹成"0.4200"，真正的超限就被吃掉了。
    """
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001
        return None


def evaluate_price(
    session: Session,
    *,
    entry: CatalogEntry,
    line_price: Any,
    line_unit: str | None,
    line_spec: str | None,
    version_triple: str,
    price_version: str | None,
    region_codes: tuple[str, ...] = ("CN",),
    source_ref: str | None = None,
    day: date | None = None,
) -> PriceEvaluation:
    """判定一条费用明细的限价。

    `day` 取就诊日期（版本键里已有），用于价格行自身的生效区间过滤。
    """
    if day is None:
        day = date.today()
    # 1) 目录限价不公开 → 受控未判定（HB-2），不得估算
    if entry.price_public is False:
        return PriceEvaluation(
            state=PRICE_NOT_PUBLIC,
            reason="目录限价不公开，限价不可判定（受控未判定，不阻断整件）",
        )

    price = _to_decimal(line_price)
    if price is None:
        return PriceEvaluation(
            state=PRICE_MISSING_PRICE,
            reason="费用明细缺少单价，限价不可判定（要素缺失）",
        )

    # 没有价格版本就无从判断哪一版适用 → 直接降级，不得当成 known（R2-B2 / R3-B2）
    if not price_version:
        return PriceEvaluation(
            state=PRICE_NO_PRICE_VERSION,
            line_price=price,
            reason="未确定适用的价格版本，限价不可判定（降级，不阻断）",
        )

    stmt = select(PriceStandard).where(
        PriceStandard.catalog_entry_id == entry.id,
        PriceStandard.price_version == price_version,
        # 价格行自身的生效区间必须参与筛选（R2-B2）
        PriceStandard.effective_from <= day,
        or_(PriceStandard.effective_to.is_(None), PriceStandard.effective_to >= day),
    )
    if region_codes:
        stmt = stmt.where(PriceStandard.region_code.in_(region_codes))
    rows = list(session.scalars(stmt).all())
    if not rows:
        return PriceEvaluation(
            state=PRICE_NO_PRICE_VERSION,
            line_price=price,
            price_version=price_version,
            reason="该价格版本下没有生效的价格标准，限价不可判定（降级）",
        )

    # 属地优先级：统筹区 > 省份 > CN；同优先级仍多条 → 多义，不得取任意一条（R3-B2）
    scored = sorted(
        ((_priority(r.region_code, region_codes), r) for r in rows),
        key=lambda x: x[0],
        reverse=True,
    )
    top_priority = scored[0][0]
    top = [std for prio, std in scored if prio == top_priority]
    if len(top) > 1:
        return PriceEvaluation(
            state=PRICE_AMBIGUOUS,
            line_price=price,
            price_version=price_version,
            unit=top[0].unit,
            reason="同一属地同日命中多条价格标准，限价不可判定（不得取任意一条）",
        )
    std = top[0]
    if std.limit_price is None:
        return PriceEvaluation(
            state=PRICE_NO_PRICE_VERSION,
            line_price=price,
            price_version=std.price_version,
            reason="价格标准缺少数值，限价不可判定（降级）",
        )

    # 2) 计价单位必须可比，否则不判超限
    unit_std = (std.unit or "").strip()
    unit_line = (line_unit or "").strip()
    if not unit_std or not unit_line:
        return PriceEvaluation(
            state=PRICE_UNIT_UNKNOWN,
            line_price=price,
            limit_price=std.limit_price,
            unit=unit_std or unit_line or None,
            price_version=std.price_version,
            reason="计价单位缺失，限价不可判定（不可比）",
        )
    if unit_std != unit_line:
        return PriceEvaluation(
            state=PRICE_UNIT_MISMATCH,
            line_price=price,
            limit_price=std.limit_price,
            unit=f"明细 {unit_line} / 目录 {unit_std}",
            price_version=std.price_version,
            reason=f"计价单位不一致（明细 {unit_line}，目录 {unit_std}），不可比，限价不可判定",
        )

    # 3) 规格必须一致，否则可能比的是另一个规格的价格
    spec_line = (line_spec or "").strip()
    spec_std = (entry.spec or "").strip()
    if spec_line and spec_std and spec_line != spec_std:
        return PriceEvaluation(
            state=PRICE_SPEC_MISMATCH,
            line_price=price,
            limit_price=std.limit_price,
            unit=unit_std,
            price_version=std.price_version,
            reason=f"规格不一致（明细 {spec_line}，目录 {spec_std}），不可比，限价不可判定",
        )

    # 4) 正式比较（Decimal 精确比较，不用浮点容差）
    if price > std.limit_price:
        clue = {
            "category": CATEGORY_LIMIT,
            "rule_code": RULE_LIMIT,
            "quote": f"目录支付标准 {std.limit_price} 元/{unit_std}，明细单价 {price} 元/{unit_line}",
            "source_ref": source_ref or "price_standard（价格标准）",
            "version_triple": version_triple,
            "confidence": 0.95,
            "undetermined_reason": None,
            "detail": {
                "limit_price": str(std.limit_price),
                "line_price": str(price),
                "unit": unit_std,
                "price_version": std.price_version,
                "region_code": std.region_code,
            },
        }
        return PriceEvaluation(
            state=PRICE_OVER_LIMIT,
            limit_price=std.limit_price,
            line_price=price,
            unit=unit_std,
            price_version=std.price_version,
            reason="单价高于目录支付标准",
            clue=clue,
        )

    return PriceEvaluation(
        state=PRICE_COMPLIANT,
        limit_price=std.limit_price,
        line_price=price,
        unit=unit_std,
        price_version=std.price_version,
    )
