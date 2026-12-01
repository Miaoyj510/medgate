"""费用侧与用药侧的受控枚举：线索类别与规则编号（R4-Q6）。

这些常量此前散落在三个文件里，接增量 1.13 的两库规则台账时必然要改一片。
现在集中在这里：台账接入时只需改这一处，断言里的字符串也随之收敛。

PRD 要求「分类只能来自受控枚举」——任何新类别必须先在这里登记。
"""

from __future__ import annotations

# ---- 费用侧（闸门一）线索类别 ----
CATALOG_NOT_FOUND = "目录不符"
CATALOG_CANDIDATE = "目录待确认"
CODE_INVALID = "编码不符"
CODE_AMBIGUOUS = "编码体系歧义"
INFO_MISSING = "信息缺失"
SCOPE_VIOLATION = "支付范围不符"   # 类别（线索用）；状态常量在 scope.py
LIMIT_OVER = "限价不符"

# ---- 费用侧规则编号（占位；1.13 接两库台账后改为台账里的正式编号）----
RULE_CATALOG = "COST-CATALOG-001"
RULE_CODE = "COST-CODE-004"
RULE_INFO = "COST-INFO-005"
RULE_SCOPE = "COST-SCOPE-002"
RULE_LIMIT = "COST-LIMIT-003"

# ---- 用药侧（闸门二）线索类别 ----
DRUG_CONTRAINDICATION = "配伍禁忌"
DRUG_DOSE = "剂量异常"
DRUG_INTERACTION = "药物相互作用"
DRUG_INDICATION = "适应症候选越界"
DRUG_BOXED_WARNING = "说明书提示"
DRUG_LABEL_MISSING = "说明书缺失"

# ---- 用药侧规则编号（占位）----
RULE_CONTRAINDICATION = "DRUG-CONTRA-001"
RULE_DOSE = "DRUG-DOSE-003"
RULE_INTERACTION = "DRUG-DDI-002"
RULE_INDICATION = "DRUG-IND-004"
RULE_BOXED_WARNING = "DRUG-BOX-006"
RULE_LABEL_MISSING = "DRUG-LABEL-005"
