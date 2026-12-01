"""医保目录结构化层（PRD 9.2.1）。

drug_catalog          目录条目主表：一行 = 一个 (目录版本, 通用名, 剂型规格)
drug_catalog_alias    名称别名与归一（院内名 / 商品名 → 通用名）
drug_protocol         协议期信息
price_standard        限价与价格版本（**限价判定的权威来源**）
catalog_diff          版本间差异（由版本维护流程写入，见 FR-RULE-03）

关于限价与协议期的唯一性（评审待确认 Q1 的裁决）：
  · `drug_catalog.limit_price` 与 `drug_catalog.protocol_period` 是**导入暂存位**，
    承载"该目录版本下的全国参考值"，便于导入校验与人工比对；
  · **任何限价/协议期判定一律走 `price_standard` 与 `drug_protocol`**，
    因为它们带 price_version 与 region_code 两维，是「省份 × 就诊日期 × 年度」
    三维版本键（NFR-03）的落点；
  · 判定层不得直接读 `drug_catalog.limit_price`，否则会绕过版本键。

金额统一用 Numeric(12,4)（评审待确认 Q2 的裁决）：限价判定是边界比较，
浮点误差在「价格 == 限价」「超限价几分钱」场景会误判。SQLite 下 Numeric
以 Decimal 精确返回，PostgreSQL 下为原生 numeric。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import Boolean, Date, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base

# 字段长度上限（与数据库列宽一致，导入层据此校验，避免 SQLite 放行、PG 整批失败）
MAX_LENGTHS: dict[str, int] = {
    "generic_name": 128,
    "dosage_form": 64,
    "spec": 64,
    "catalog_version": 32,
    "class_flag": 4,
    "protocol_period": 32,
    "source_ref": 256,
}


class CatalogVersion(Base):
    """目录版本登记表（增量 1.3 评审 R2-B3 的权威来源）。

    目录版本候选**不能从"已入库条目"反推**——新版本没导进去时，反推会把旧版
    判成唯一，从而静默放行错版。本表登记"某个目录版本在这个区间内有效"这一事实，
    版本解析以本表为准：

      · 区间重叠 → HB-1 硬阻断（换版过渡期必须人工指定）
      · 登记了但 entry_count = 0 → HB-1 硬阻断（版本在册但一条都没导进来）
    """

    __tablename__ = "catalog_version"
    __table_args__ = (
        UniqueConstraint("catalog_version", name="uq_catalog_version"),
        Index("ix_catalog_version_range", "effective_from", "effective_to"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_version: Mapped[str] = mapped_column(String(32))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))
    entry_count: Mapped[int] = mapped_column(Integer, default=0)
    imported_at: Mapped[date | None] = mapped_column(Date)


class CatalogEntry(Base):
    __tablename__ = "drug_catalog"
    __table_args__ = (
        UniqueConstraint(
            "catalog_version", "generic_name", "dosage_form", "spec",
            name="uq_catalog_entry",
        ),
        Index("ix_catalog_entry_name", "generic_name"),
        Index("ix_catalog_entry_version", "catalog_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_version: Mapped[str] = mapped_column(String(32))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date] = mapped_column(Date)
    generic_name: Mapped[str] = mapped_column(String(128))
    dosage_form: Mapped[str] = mapped_column(String(64))
    spec: Mapped[str] = mapped_column(String(64))
    class_flag: Mapped[str] = mapped_column(String(4))          # 甲 / 乙
    restriction_text: Mapped[str | None] = mapped_column(Text)  # 限定支付范围（备注）
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))  # 导入暂存位
    price_public: Mapped[bool] = mapped_column(Boolean, default=True)
    protocol_period: Mapped[str | None] = mapped_column(String(32))  # 导入暂存位
    source_ref: Mapped[str | None] = mapped_column(String(256))

    protocol: Mapped["DrugProtocol"] = relationship(
        back_populates="entry", uselist=False, passive_deletes=True)
    prices: Mapped[list["PriceStandard"]] = relationship(
        back_populates="entry", cascade="all, delete-orphan"
    )


class CatalogAlias(Base):
    """名称归一：把院内名/商品名映射到目录通用名 + 剂型规格。

    归一失败时不猜测，返回候选集交人工确认（FR-CAT-06）。
    """

    __tablename__ = "drug_catalog_alias"
    __table_args__ = (
        UniqueConstraint("alias_type", "alias_name", "generic_name", name="uq_alias"),
        Index("ix_alias_norm_key", "norm_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    alias_type: Mapped[str] = mapped_column(String(32))   # 通用名 / 商品名 / 院内名
    alias_name: Mapped[str] = mapped_column(String(128))
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True)  # 主用别名
    norm_key: Mapped[str] = mapped_column(String(160))    # 归一后的匹配键
    generic_name: Mapped[str] = mapped_column(String(128))
    dosage_form: Mapped[str | None] = mapped_column(String(64))
    spec: Mapped[str | None] = mapped_column(String(64))
    source_ref: Mapped[str | None] = mapped_column(String(256))


class DrugProtocol(Base):
    """协议期药品的协议区间（FR-CAT-07）。判定以此表为准。"""

    __tablename__ = "drug_protocol"
    __table_args__ = (UniqueConstraint("catalog_entry_id", name="uq_protocol_entry"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_entry_id: Mapped[int] = mapped_column(ForeignKey("drug_catalog.id", ondelete="CASCADE"))
    protocol_start: Mapped[date | None] = mapped_column(Date)
    protocol_end: Mapped[date | None] = mapped_column(Date)
    scope_text: Mapped[str | None] = mapped_column(Text)

    entry: Mapped["CatalogEntry"] = relationship(
        back_populates="protocol", passive_deletes=True)


class PriceStandard(Base):
    """限价与价格版本（catalog_id + price_version + region_code）。

    **限价判定的权威来源**：带价格版本与地区维度，可被三维版本键精确定位。
    """

    __tablename__ = "price_standard"
    __table_args__ = (
        # 唯一键含生效起：允许同一季度内分时段调价（多行），区间重叠由导入器报错
        UniqueConstraint("catalog_entry_id", "price_version", "region_code", "effective_from",
                         name="uq_price_entry"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    catalog_entry_id: Mapped[int] = mapped_column(ForeignKey("drug_catalog.id", ondelete="CASCADE"))
    price_version: Mapped[str] = mapped_column(String(32))
    # 目录版本：价格标准必须挂在某个目录版本上，否则"2026 版目录配 2025Q4 价格"
    # 这种最常见的错配无法被识别（R4-B5 / R4-Q5）
    catalog_version: Mapped[str | None] = mapped_column(String(32))
    region_code: Mapped[str] = mapped_column(String(32))     # 省份或统筹区
    limit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 4))
    # 计价单位（支 / 片 / 粒 / 盒…）：单位或规格不可比时**不得判超限**，
    # 否则会把「盒价 vs 片价」误判成超限（增量 1.7）
    unit: Mapped[str | None] = mapped_column(String(16))
    source_ref: Mapped[str | None] = mapped_column(String(256))
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)

    entry: Mapped["CatalogEntry"] = relationship(back_populates="prices")


class CatalogDiff(Base):
    """目录版本间差异（由版本维护流程写入，FR-RULE-03 / FR-CAT-04）。"""

    __tablename__ = "catalog_diff"
    __table_args__ = (UniqueConstraint("from_version", "to_version", "change_type", "item_key",
                                       name="uq_diff"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    from_version: Mapped[str] = mapped_column(String(32))
    to_version: Mapped[str] = mapped_column(String(32))
    change_type: Mapped[str] = mapped_column(String(16))     # added / removed / changed
    item_key: Mapped[str] = mapped_column(String(200))        # 通用名+剂型规格
    detail: Mapped[str | None] = mapped_column(Text)
    detected_at: Mapped[date | None] = mapped_column(Date)


class PriceItemMapping(Base):
    """医疗服务价格项目立项指南的新旧项目映射（FR-COST-08）。

    立项指南已印发 17 批并附新项目 ↔ 旧项目映射表；价格项目跨版本对齐靠这张表，
    用来在编码核查时说明"这条明细用的是旧项目号，对应新项目是哪个"。
    """

    __tablename__ = "price_item_mapping"
    __table_args__ = (
        UniqueConstraint("old_code", "guide_batch", name="uq_price_item_mapping"),
        Index("ix_price_item_new", "new_code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    old_code: Mapped[str] = mapped_column(String(32))
    new_code: Mapped[str] = mapped_column(String(32))
    old_name: Mapped[str | None] = mapped_column(String(128))
    new_name: Mapped[str | None] = mapped_column(String(128))
    guide_batch: Mapped[str | None] = mapped_column(String(32))   # 立项指南批次
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    source_ref: Mapped[str | None] = mapped_column(String(256))
