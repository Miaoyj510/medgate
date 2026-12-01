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
SCOPE_VIOLATION = "支付范围不符"   # 类别（线索用）；状态常量在 scope.py
LIMIT_OVER = "限价不符"

# ================= 已启用：用药侧（闸门二）线索类别 =================
DRUG_CONTRAINDICATION = "配伍禁忌"
DRUG_INTERACTION = "药物相互作用"   # 增量 1.9 启用
DRUG_DOSE = "剂量异常"
DRUG_INDICATION = "适应症候选越界"
DRUG_BOXED_WARNING = "说明书提示"   # 提示类，不是违规

# ================= 规则编号（占位；1.13 接两库台账后改为台账里的正式编号）=====
RULE_CATALOG = "COST-CATALOG-001"
RULE_CODE = "COST-CODE-004"
RULE_INFO = "COST-INFO-005"
RULE_SCOPE = "COST-SCOPE-002"
RULE_LIMIT = "COST-LIMIT-003"
RULE_CONTRAINDICATION = "DRUG-CONTRA-001"
RULE_DOSE = "DRUG-DOSE-003"
RULE_INTERACTION = "DRUG-DDI-002"
RULE_INDICATION = "DRUG-IND-004"
RULE_BOXED_WARNING = "DRUG-BOXED-006"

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
}
