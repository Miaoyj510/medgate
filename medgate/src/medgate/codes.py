"""受控枚举：线索类别、规则编号、治理类别、线索主体类型。

放在包顶层而不是 `cost/` 下：闸门二（drugs）与编码核查（coding）都要引用同一份
受控枚举，放在 `cost` 包里会形成包级循环依赖（cost → coding → cost）。

这些常量此前散落在多个文件里，接增量 1.13 的两库规则台账时必然要改一片。
现在集中在这里：台账接入时只需改这一处，断言里的字符串也随之收敛。

PRD 要求「分类只能来自受控枚举」——任何新类别必须先在这里登记。

三段划分：
  · **已启用**：本轮真的有代码产出该类别线索；
  · **治理待办**：不是线索，是"数据缺口"，只进 governance_backlog（R5-Q1）；
  · **预留**：常量先占位，尚未产出该类别线索（避免读者误以为已判定）。
"""

from __future__ import annotations

# ================= 已启用：费用侧（闸门一）线索类别 =================
CATALOG_NOT_FOUND = "目录不符"
# 注：PRD FR-COST-04 的五类里没有"目录待确认"。这里保留它，是为了把
# "通用名命中但剂型/规格未唯一确定"与"确实不在目录里"区分开——
# 前者是待人工确认，后者是确定的目录不符。该类别属于 **PRD 五类之外的受控扩展**，
# 接 1.13 台账时需要同步登记（R5-Q6）。
CATALOG_CANDIDATE = "目录待确认"
CODE_INVALID = "编码不符"
CODE_AMBIGUOUS = "编码体系歧义"
INFO_MISSING = "信息缺失"
# 别名：coding/review.py 用的历史名字，保持两处可用同一常量
CATEGORY_INFO_MISSING = INFO_MISSING
SCOPE_VIOLATION = "支付范围不符"   # 类别（线索用）；状态常量在 scope.py
LIMIT_OVER = "限价不符"
PROTOCOL_OUT = "协议期外"           # 协议期外的支付状态不可判定（FR-CAT-07）
PRICE_ITEM_MISALIGNED = "价格项目版本不对齐"  # 立项指南新旧项目映射（FR-COST-08）

# ================= 已启用：用药侧（闸门二）线索类别 =================
DRUG_CONTRAINDICATION = "配伍禁忌"
DRUG_INTERACTION = "药物相互作用"   # 增量 1.9 启用
DRUG_DOSE = "剂量异常"
DRUG_INDICATION = "适应症候选越界"
DRUG_BOXED_WARNING = "说明书提示"   # 提示类，不是违规
DRUG_HIGH_ALERT = "高警示药品"        # 院内高警示清单命中（FR-DRUG-04）
DRUG_HOSPITAL_CONSTRAINT = "院内约束"  # 药事会制度 / 专科路径 / 集采（FR-DRUG-07）

# ================= 规则编号（占位；1.13 接两库台账后改为台账里的正式编号）=====
RULE_CATALOG = "COST-CATALOG-001"
RULE_CODE = "COST-CODE-004"
RULE_INFO = "COST-INFO-005"
RULE_SCOPE = "COST-SCOPE-002"
RULE_LIMIT = "COST-LIMIT-003"
RULE_PROTOCOL = "COST-PROTOCOL-008"
RULE_PRICE_ITEM = "COST-PRICEITEM-009"
RULE_CONTRAINDICATION = "DRUG-CONTRA-001"
RULE_DOSE = "DRUG-DOSE-003"
RULE_INTERACTION = "DRUG-DDI-002"
RULE_INDICATION = "DRUG-IND-004"
RULE_BOXED_WARNING = "DRUG-BOXED-006"
RULE_HIGH_ALERT = "DRUG-HIGHALERT-008"
RULE_HOSPITAL = "DRUG-HOSPITAL-009"

# ================= 判定点 → 台账规则族（R10-B1）=================
# 判定层此前只认上面这 14 个**内置默认号**，与规则台账里的候选规则号
# （COST-LIMIT-001…）是两套互不相通的编号，交集只有 2 个。
# 现在判定层按**规则族**去生产规则集解析正式规则号；族内多候选判歧义并排除。
# 判定点 = 产生该类别线索的检查线，规则族 = RuleCandidate.rule_family。
RULE_FAMILY_BY_CHECK: dict[str, str] = {
    "catalog": "COST-CATALOG",
    "code": "COST-CODE",
    "info": "COST-INFO",
    "scope": "COST-SCOPE",
    "limit": "COST-LIMIT",
    "protocol": "COST-PROTOCOL",
    "price_item": "COST-PRICEITEM",
    "contraindication": "DRUG-CONTRA",
    "dose": "DRUG-DOSE",
    "interaction": "DRUG-DDI",
    "indication": "DRUG-IND",
    "boxed_warning": "DRUG-BOXED",
    "high_alert": "DRUG-HIGHALERT",
    "hospital": "DRUG-HOSPITAL",
}

# 线索类别 → 判定点。判定层据此去台账解析规则号（R10-B1）。
RULE_CHECK_BY_CATEGORY: dict[str, str] = {
    CATALOG_NOT_FOUND: "catalog",
    CATALOG_CANDIDATE: "catalog",
    CODE_INVALID: "code",
    CODE_AMBIGUOUS: "code",
    INFO_MISSING: "info",
    SCOPE_VIOLATION: "scope",
    LIMIT_OVER: "limit",
    PROTOCOL_OUT: "protocol",
    PRICE_ITEM_MISALIGNED: "price_item",
    DRUG_CONTRAINDICATION: "contraindication",
    DRUG_INTERACTION: "interaction",
    DRUG_DOSE: "dose",
    DRUG_INDICATION: "indication",
    DRUG_BOXED_WARNING: "boxed_warning",
    DRUG_HIGH_ALERT: "high_alert",
    DRUG_HOSPITAL_CONSTRAINT: "hospital",
}

# ================= 治理待办类别（不是线索，只进 governance_backlog）=====
# R5-Q1：「说明书缺失」是机构的数据缺口，不是处方本身有问题。
# 把它当线索抛进临床端，会让"没建说明书库"看起来像"处方问题很多"。
GOV_LABEL_MISSING = "说明书缺失"
GOV_LABEL_AMBIGUOUS = "说明书版本歧义"
GOV_LABEL_SPEC = "说明书规格未覆盖"
GOV_NAME_AMBIGUOUS = "名称归一不唯一"
GOV_UNIT_INCOMPARABLE = "剂量单位不可比"
GOV_ELEMENT_UNREGISTERED = "适应症要素未登记"
GOV_DDI_NOT_COVERED = "DDI 库未覆盖该药对"
GOV_KEYWORDS_MISSING = "说明书未登记过敏原关键词"
GOV_INFO_MISSING = "要素缺失"          # LLM 抽取缺字段（DG-4）

# ================= 预留（尚未产出该类别线索）=================
# 「说明书缺失」原先作为线索类别存在，第 5 轮评审指出它是数据缺口而非违规，
# 已移到上面的治理待办段；这里保留占位说明，避免历史文档对不上。

# ================= 线索主体类型（跨闸门合并的键，R5-S3 / R5-Q4）=================
SUBJECT_FEE_LINE = "fee_line"          # 费用明细
SUBJECT_PRESCRIPTION = "prescription"  # 处方
SUBJECT_DRUG_PAIR = "drug_pair"        # 药品对（DDI）

# ================= 线索分组（提示类与违规类分开计数，R5-S2）=================
GROUP_VIOLATION = "violation"   # 需处置：配伍禁忌、剂量异常、相互作用、支付范围不符、限价不符、目录不符、编码不符
GROUP_ADVISORY = "advisory"     # 提示：说明书提示（黑框警告）、目录待确认、信息缺失
GROUP_CANDIDATE = "candidate"   # 候选：适应症候选越界（需人工判定，不作结论）

# ================= 类别 → 线索分组（提示类与违规类分开计数，R5-S2）=================
CATEGORY_GROUP: dict[str, str] = {
    CATALOG_NOT_FOUND: GROUP_VIOLATION,
    CATALOG_CANDIDATE: GROUP_ADVISORY,
    CODE_INVALID: GROUP_VIOLATION,
    CODE_AMBIGUOUS: GROUP_ADVISORY,
    INFO_MISSING: GROUP_ADVISORY,
    SCOPE_VIOLATION: GROUP_VIOLATION,
    LIMIT_OVER: GROUP_VIOLATION,
    DRUG_CONTRAINDICATION: GROUP_VIOLATION,
    DRUG_INTERACTION: GROUP_VIOLATION,
    DRUG_DOSE: GROUP_VIOLATION,
    DRUG_INDICATION: GROUP_CANDIDATE,
    DRUG_BOXED_WARNING: GROUP_ADVISORY,
    DRUG_HIGH_ALERT: GROUP_ADVISORY,
    DRUG_HOSPITAL_CONSTRAINT: GROUP_ADVISORY,
}

# ================= 编排层受控枚举（R6-S9）=================
# 编排层的状态、冲突类型、硬阻断与降级编号此前是裸字符串，
# 与 PRD 8.7 / 8.8 / 8.11 的编号对不上，现集中登记。

# --- 案件状态 ---
STATUS_COMPLETED = "completed"        # 两闸门都跑完且无冲突
STATUS_NEEDS_HUMAN = "needs_human"    # 有冲突 / 有降级 / 需人工判断
STATUS_BLOCKED = "blocked"            # 硬阻断（HB-1 / 版本声明冲突 / 闸门执行失败）
STATUS_DEGRADED = "degraded"          # 至少一个闸门降级（DG-*）
STATUS_PENDING_SIGNOFF = "pending_signoff"   # 等待双岗签核（增量 1.11）
STATUS_SIGNED = "signed"              # 双岗齐备（增量 1.11）
STATUS_APPEALED = "appealed"          # 申诉中（增量 1.12）
STATUS_ARCHIVED = "archived"          # 已归档

# --- 跨闸门冲突类型（PRD 8.10）---
CONFLICT_SEMANTIC = "语义冲突"
CONFLICT_DATA = "数据冲突"
CONFLICT_VERSION = "版本声明冲突"
CONFLICT_TYPES = (CONFLICT_SEMANTIC, CONFLICT_DATA, CONFLICT_VERSION)

# --- 硬阻断编号（PRD 8.7）---
HB_VERSION_UNRESOLVED = "HB-1"        # 版本无法唯一解析
HB_LIMIT_NOT_PUBLIC = "HB-2"         # 限价不公开（受控未判定）
HB_EVIDENCE_MISSING = "HB-4"         # 线索四要素缺一即丢弃
HB_CROSS_KB = "HB-5"                 # 跨闸门读对方的知识库
HB_SIGNOFF_MISSING = "HB-6"          # 双岗任一未签核
HB_PACKET_INCOMPLETE = "HB-7"        # 归档前证据包六层不齐
HB_SIGNOFF_ROLE = "HB-9"             # 签核人角色与闸门要求不符
HB_SNAPSHOT_UNAVAILABLE = "HB-10"    # 申诉复核时原版本快照不可用
HB_SIGNOFF_FIELDS = "HB-11"          # 签核记录六要素不齐

# --- 降级编号（PRD 8.8）---
DG_DRUG_KB_UNAVAILABLE = "DG-1"       # 说明书/DDI 检索不可用
DG_CATALOG_UNAVAILABLE = "DG-2"       # 目录检索不可用
DG_GATE_ERROR = "DG-GATE"             # 闸门执行异常（编排层自用）

# --- 审计事件名（PRD 8.11）---
EVENT_CLUE_CREATED = "gate.clue.created"
EVENT_VERSION_RESOLVED = "gate.version.resolved"
EVENT_COVERAGE_UPDATED = "gate.coverage.updated"
EVENT_CONFLICT_FLAGGED = "crossgate.conflict.flagged"
EVENT_HUMAN_SIGNED = "human.gate.signed"
EVENT_HUMAN_REJECTED = "human.gate.rejected"
EVENT_HUMAN_ESCALATED = "human.gate.escalated"
EVENT_EVIDENCE_DROPPED = "output.evidence.dropped"
EVENT_DEGRADE_TRIGGERED = "degrade.triggered"
EVENT_APPEAL_SUBMITTED = "appeal.submitted"
EVENT_APPEAL_PACKET = "appeal.packet.ready"
EVENT_APPEAL_DECIDED = "appeal.decided"

# --- 签核角色（PRD 6.6 FR-GATE-01）---
ROLE_COST_REVIEWER = "医保办审核员"
ROLE_CLINICAL_PHARMACIST = "临床药师"
ROLE_RULE_MAINTAINER = "规则维护岗"
SIGNOFF_ROLES = (ROLE_COST_REVIEWER, ROLE_CLINICAL_PHARMACIST)

# --- 签核结论 ---
SIGNOFF_AGREE = "agree"              # 认可线索
SIGNOFF_REJECT = "reject"            # 驳回
SIGNOFF_ESCALATE = "escalate"        # 升级
SIGNOFF_CONCLUSIONS = (SIGNOFF_AGREE, SIGNOFF_REJECT, SIGNOFF_ESCALATE)

# --- 申诉结论（PRD 6.5 FR-APPEAL-04）---
APPEAL_UPHELD = "维持"
APPEAL_CLUE_WITHDRAWN = "撤销线索"
APPEAL_RULE_FIX = "修正规则"
APPEAL_ESCALATE_MANUAL = "升级人工"
APPEAL_CONCLUSIONS = (APPEAL_UPHELD, APPEAL_CLUE_WITHDRAWN, APPEAL_RULE_FIX,
                      APPEAL_ESCALATE_MANUAL)

# ================= 结论口径声明（FR-COST-06 / FR-DRUG-06 / PRD 11.7）=================
# 这不是文档措辞，而是**随结果一起输出的字段**：任何看到线索的人
# 都必须能就地读到"这是待核线索，不是拒付认定，也不是违规认定"。
OUTPUT_DISCLAIMER = (
    "本结果为**待核线索**与依据引用，不构成拒付认定、违规认定或临床结论；"
    "费用侧结论由医保办作出，用药侧结论由临床药师作出。"
)
OUTPUT_DISCLAIMER_SCOPE = (
    "未判定条目表示本轮依据不足，不得读作「没有问题」，也不得读作「存在问题」。"
)


# ================= LLM 要素抽取层（增量 1.19）=================
# 大模型只做抽取 / 归类 / 依据说明三类辅助任务，**不产出任何判定结论**
# （PRD 14.5 Prompt 使用纪律 / LB-1 / NFR-01）。下面这几个编号只用于
# 「抽取过程本身的健康度」，不是审核结论。

# 抽取结果里的要素类别（受控枚举，模型输出越界的键一律丢弃）
EXTRACT_DRUG = "drug"              # 药品要素
EXTRACT_DIAGNOSIS = "diagnosis"    # 诊断要素
EXTRACT_FIELDS = (EXTRACT_DRUG, EXTRACT_DIAGNOSIS)

# 患者材料里的指令性语句 → 标注 UNTRUSTED_CONTENT，不进入指令通道（HB-8）
GUARD_UNTRUSTED = "UNTRUSTED_CONTENT"

# 模型输出里出现的「结论类」键 → 视为越权，直接丢弃并计数
# （模型不参与判定：它没有资格说"合规 / 违规 / 应拒付"）
VERDICT_KEYS = (
    "结论", "是否合规", "是否违规", "合规", "违规", "拒付", "通过", "不通过",
    "conclusion", "verdict", "compliant", "compliance", "is_valid", "decision",
    "should_reject", "recommendation",
)

# 降级编号（PRD 8.8）
DG_EXTRACTION_MISSING = "DG-4"     # 抽取失败或输出缺字段 → 重试 1 次后出「要素缺失」清单
DG_MODEL_UNAVAILABLE = "DG-10"     # 模型服务不可用 → 纯规则 + 人工模式

