"""规则批次、候选规则、发布与命中（增量 1.13）。

对应 PRD 6.4 FR-RULE-01~06、9.5「两库规则批次 → 可判定规则的转换流水线」。

四张表：

  rule_batch     S1 批次登记：批次号、发布批次、药理类别、发布方、来源
  rule_candidate S2~S8 候选规则：原条款文本、审核逻辑、逻辑依据、知识点、
                 对应编码 → 语义分类 → 边界标记 → DSL → 数据绑定 → 人工确认
  rule_release   S10 发布与灰度：按规则族 / 科室灰度，可回滚，切换留痕
  rule_hit       规则命中记录：案件 × 规则 × 主体，影子运行与命中分布的来源

三条纪律：

  1. **候选 ≠ 生产规则**（FR-RULE-02）：候选规则必须经人工确认才进入生产规则集，
     并保留原批次号、原条款文本与转换人。跨类、边界项、绑定失败项**必审**。
  2. **一个规则只能读一个知识库**（PRD 9.4 / LB-5）：同时引用费用侧字段与
     用药侧字段的规则被判为**跨类 + 边界项**，不得直接发布——
     两个闸门各有独立知识库，跨库互推是本项目最常见也最容易被追问的错误。
  3. **地方增补不静默覆盖**（FR-RULE-05）：命名空间 `LOCAL-{统筹区}-{年份}-{序号}`，
     声明优先级与属地效力；与国家规则冲突时显式提示并留痕。
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base

# 候选规则状态（转换流水线 S3~S8）
CANDIDATE_DRAFT = "draft"              # 已登记，未分类
CANDIDATE_CLASSIFIED = "classified"    # 已分类（含跨类）
CANDIDATE_BOUND = "bound"              # 数据绑定成功
CANDIDATE_CONFIRMED = "confirmed"      # 人工确认（FR-RULE-02）
CANDIDATE_RELEASED = "released"        # 已发布（灰度中）
CANDIDATE_REJECTED = "rejected"        # 人工退回

# 语义分类（S3）
CLASS_COST = "费用类"
CLASS_DRUG = "用药类"
CLASS_CROSS = "跨类"
CLASS_UNCLASSIFIED = "未分类"
CLASSIFICATIONS = (CLASS_COST, CLASS_DRUG, CLASS_CROSS, CLASS_UNCLASSIFIED)

# 灰度范围（S10）
SCOPE_FAMILY = "family"      # 按规则族
SCOPE_DEPARTMENT = "dept"    # 按科室
SCOPE_GLOBAL = "global"      # 全量


class RuleBatch(Base):
    """S1：两库规则批次登记。"""

    __tablename__ = "rule_batch"
    __table_args__ = (UniqueConstraint("batch_no", name="uq_rule_batch"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_no: Mapped[str] = mapped_column(String(64))
    publish_batch: Mapped[str | None] = mapped_column(String(64))
    pharmacology_class: Mapped[str | None] = mapped_column(String(64))
    publisher: Mapped[str | None] = mapped_column(String(64))
    source_ref: Mapped[str | None] = mapped_column(String(256))
    registered_by: Mapped[str | None] = mapped_column(String(64))
    registered_at: Mapped[datetime] = mapped_column(DateTime)


class RuleCandidate(Base):
    """S2~S8：一条候选规则及其全部转换痕迹。"""

    __tablename__ = "rule_candidate"
    __table_args__ = (
        UniqueConstraint("batch_no", "rule_code", name="uq_rule_candidate"),
        Index("ix_candidate_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    batch_no: Mapped[str] = mapped_column(String(64))
    rule_code: Mapped[str] = mapped_column(String(64))       # 候选规则号
    rule_name: Mapped[str] = mapped_column(String(128))
    source_clause_text: Mapped[str | None] = mapped_column(Text)   # 原条款文本（必留）
    logic_text: Mapped[str | None] = mapped_column(Text)           # 审核逻辑
    rationale: Mapped[str | None] = mapped_column(Text)            # 逻辑依据
    knowledge_points: Mapped[str | None] = mapped_column(Text)     # 知识点明细
    code_anchors: Mapped[str | None] = mapped_column(Text)         # 对应医保编码
    rule_family: Mapped[str | None] = mapped_column(String(64))
    namespace: Mapped[str | None] = mapped_column(String(64))       # LOCAL-统筹区-年份-序号
    region_code: Mapped[str | None] = mapped_column(String(32))
    priority: Mapped[int] = mapped_column(Integer, default=10)
    # 候选规则自身的生效日：发布时**默认从这一天生效**（R10-B1）。
    # 此前 release() 默认取 date.today()，历史案件按就诊日回放时
    # 取不到当时的发布集，FR-GATE-04「重建当时规则版本」落空。
    effective_from: Mapped[date | None] = mapped_column(Date)
    classification: Mapped[str] = mapped_column(String(16), default=CLASS_UNCLASSIFIED)
    boundary_flag: Mapped[bool] = mapped_column(default=False)
    dsl_json: Mapped[str | None] = mapped_column(Text)             # S5 条件形式化
    binding_json: Mapped[str | None] = mapped_column(Text)          # S6 数据绑定
    binding_ok: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(String(16), default=CANDIDATE_DRAFT)
    converted_by: Mapped[str | None] = mapped_column(String(64))   # 转换人
    confirmed_by: Mapped[str | None] = mapped_column(String(64))   # 人工确认人
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime)
    review_note: Mapped[str | None] = mapped_column(Text)          # 人工复核意见
    source_ref: Mapped[str | None] = mapped_column(String(256))


class RuleConfirmation(Base):
    """S8 的人工确认记录（PRD 9.5：药师（用药类）+ 医保办（费用类）+ 规则维护岗（三方））。

    此前只有一个 `confirmed_by` 字段，**表达不出"三方都确认过"**——
    而 S8 是全量必审步骤。现在一条候选对应多条确认记录，
    齐备与否由 `pipeline.confirm()` 按分类判定（R8-B6）。
    """

    __tablename__ = "rule_confirmation"
    __table_args__ = (
        UniqueConstraint("candidate_id", "role", name="uq_rule_confirmation_role"),
        Index("ix_rule_confirmation_candidate", "candidate_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    candidate_id: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(32))
    confirmer: Mapped[str] = mapped_column(String(64))
    conclusion: Mapped[str] = mapped_column(String(16))   # agree / reject
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)


class RuleRelease(Base):
    """S10：发布与灰度（可回滚，切换记录留痕）。"""

    __tablename__ = "rule_release"
    __table_args__ = (Index("ix_release_rule", "rule_code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    rule_code: Mapped[str] = mapped_column(String(64))
    namespace: Mapped[str] = mapped_column(String(64), default="CN")
    version: Mapped[str] = mapped_column(String(32))
    scope_type: Mapped[str] = mapped_column(String(16), default=SCOPE_GLOBAL)
    scope_value: Mapped[str | None] = mapped_column(String(64))
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    released_by: Mapped[str | None] = mapped_column(String(64))
    released_at: Mapped[datetime] = mapped_column(DateTime)
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime)
    rollback_reason: Mapped[str | None] = mapped_column(Text)


class RuleCodeRegistry(Base):
    """规则号注册表（R7-S9）。

    线索与卷宗里**只存 code**；上线后台账改号不能回头改历史卷宗，
    所以 code → 台账号的映射按启用区间留在注册表里，回放时按当时版本解析。
    没有登记进注册表的规则号，等于历史依据编号悬空。
    """

    __tablename__ = "rule_code_registry"
    __table_args__ = (
        UniqueConstraint("code", "effective_from", name="uq_rule_code_registry"),
        Index("ix_rule_code", "code"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(64))          # 代码里引用的稳定号
    official_no: Mapped[str | None] = mapped_column(String(64))  # 台账正式编号
    source: Mapped[str | None] = mapped_column(String(128))      # 国家 / 地方 / 院内
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(Text)


class RuleHit(Base):
    """规则命中记录：案件 × 规则 × 主体（S9 影子运行 / FR-RULE-06 命中分布）。

    **带唯一键**（R8-B4）：同一件跑两次影子不能让命中数翻倍，
    否则 FR-RULE-06 的命中分布直接失真。

    `origin` 区分两类事实，影子比对才有发现力：

      · `rule`  = 系统规则命中；
      · `human` = 人工在复核中**另外发现**的问题（规则没报）。
        没有这一类，"漏报"就只能拿"签核全集 − 命中"算，而两者同源 → 恒为空。
    """

    __tablename__ = "rule_hit"
    __table_args__ = (
        UniqueConstraint(
            "case_id", "rule_code", "subject_type", "subject_ref", "origin",
            name="uq_rule_hit",
        ),
        Index("ix_hit_case", "case_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    rule_code: Mapped[str] = mapped_column(String(64))
    subject_type: Mapped[str | None] = mapped_column(String(32))
    subject_ref: Mapped[str | None] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(16), default="rule")
    category: Mapped[str | None] = mapped_column(String(32))
    hit_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    shadow: Mapped[bool] = mapped_column(default=False)   # 影子模式：只记录不干预


class ClueOutcome(Base):
    """人工对单条线索的处置结论（签核落到了哪几条线索上）。

    签核记录是**按闸门**签的，影子运行要的是**按线索**的对错——
    没有这一层，误报/漏报只能靠整件推定（R8-B4）。
    """

    __tablename__ = "clue_outcome"
    __table_args__ = (
        UniqueConstraint("case_id", "subject_ref", "role", name="uq_clue_outcome"),
        Index("ix_clue_outcome_case", "case_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64))
    subject_ref: Mapped[str] = mapped_column(String(64))
    rule_code: Mapped[str | None] = mapped_column(String(64))
    category: Mapped[str | None] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(16))     # agree / reject
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime)
