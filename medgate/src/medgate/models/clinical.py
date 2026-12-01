"""临床侧参考数据：适应症字典、高警示清单、严重程度策略、院内约束层（增量 1.17）。

对应 PRD：
  FR-DRUG-03 适应症**双向**匹配需要的「药品 → 适应症 / ICD 建议对照」字典
  FR-DRUG-04 院内**高警示药品清单**（命中项强制输出 boxed_warning 全文提示）
  FR-DRUG-05 严重程度分级**要处置到什么程度由数据决定**（不写死在代码里）
  FR-DRUG-07 院内约束层：药事会制度 / 专科路径 / 集采目录（标注来源与版本）

一条纪律贯穿本文件：**院内数据必须带来源与版本**。
没有出处的院内规则无法进入审核结论——它只是某个人的偏好。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Boolean, Date, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class IndicationCatalog(Base):
    """药品 → 适应症要素 + ICD 建议对照（FR-DRUG-03 双向匹配的另一半）。

    说明书里的适应症是文本；这里是**结构化对照**：这个药对应哪些诊断编码。
    有了它才能双向比对——既看「药的适应症是否覆盖病例」，
    也看「病例的诊断是否登记在本品的适应症字典里」。
    """

    __tablename__ = "indication_catalog"
    __table_args__ = (
        UniqueConstraint("generic_name", "dosage_form", "spec",
                         "effective_from", name="uq_indication"),
        Index("ix_indication_name", "generic_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    generic_name: Mapped[str] = mapped_column(String(128))
    dosage_form: Mapped[str | None] = mapped_column(String(64))
    spec: Mapped[str | None] = mapped_column(String(64))
    indication_elements: Mapped[str | None] = mapped_column(Text)  # 逗号分隔要素
    icd_codes: Mapped[str | None] = mapped_column(Text)           # 逗号分隔 ICD 码
    source_ref: Mapped[str | None] = mapped_column(String(256))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)


class HighAlertDrug(Base):
    """院内高警示药品清单（FR-DRUG-04）。

    命中项**强制**输出说明书的黑框警告全文；
    清单本身要带来源与版本，否则"高警示"就成了随手勾选。
    """

    __tablename__ = "high_alert_drug"
    __table_args__ = (
        UniqueConstraint("generic_name", "dosage_form", "spec",
                         "effective_from", name="uq_high_alert"),
        Index("ix_high_alert_name", "generic_name"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    generic_name: Mapped[str] = mapped_column(String(128))
    dosage_form: Mapped[str | None] = mapped_column(String(64))
    spec: Mapped[str | None] = mapped_column(String(64))
    require_boxed_warning: Mapped[bool] = mapped_column(Boolean, default=True)
    source_ref: Mapped[str | None] = mapped_column(String(256))
    version: Mapped[str | None] = mapped_column(String(32))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)


class SeverityPolicy(Base):
    """严重程度 → 处置策略（FR-DRUG-05）。

    PRD 只要求"分级采用数据自带分级 + 展示层附管理策略"；
    至于"哪一档要处置"，是**院内策略**，应当由数据给而不是写死在代码里。
    缺表时回落到代码里的保守默认，不阻断判定。
    """

    __tablename__ = "severity_policy"
    __table_args__ = (UniqueConstraint("severity", name="uq_severity_policy"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    severity: Mapped[str] = mapped_column(String(16))
    group: Mapped[str] = mapped_column(String(16))      # violation / advisory / candidate
    priority: Mapped[int] = mapped_column(Integer, default=50)
    require_action: Mapped[bool] = mapped_column(Boolean, default=True)
    management_hint: Mapped[str | None] = mapped_column(Text)
    source_ref: Mapped[str | None] = mapped_column(String(256))
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)


class HospitalConstraint(Base):
    """院内约束层（FR-DRUG-07）：药事会制度 / 专科路径 / 集采目录。

    `kind` 区分三类；`scope` 是适用药品（逗号分隔通用名，空 = 全院适用）。
    每条都必须带来源与版本——院内规则要能被追溯。
    """

    __tablename__ = "hospital_constraint"
    __table_args__ = (
        UniqueConstraint("kind", "title", "version", name="uq_hospital_constraint"),
        Index("ix_constraint_kind", "kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(24))     # 药事会制度 / 专科路径 / 集采目录
    title: Mapped[str] = mapped_column(String(128))
    content: Mapped[str | None] = mapped_column(Text)
    scope: Mapped[str | None] = mapped_column(Text)   # 逗号分隔通用名，空=全院
    source_ref: Mapped[str | None] = mapped_column(String(256))
    version: Mapped[str | None] = mapped_column(String(32))
    region_code: Mapped[str | None] = mapped_column(String(32))
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
