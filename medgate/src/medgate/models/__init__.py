"""ORM 模型。表结构按 PRD 9.2.1 的目录结构化层设计。

要点：
  · 目录层只走确定性查询，不进向量库（FR-CAT-02）；
  · 每条记录都带版本信息（catalog_version + effective_from/to），支撑「省份 × 就诊日期 × 年度」三维版本键；
  · 限价不公开的行 price_public=False 且 limit_price 为空，判定时输出「限价不可判定」，不估算。
  · 说明书与 DDI 是**用药侧独立知识库**（PRD 9.4）：闸门二不读目录，闸门一不读说明书。
"""

from .base import Base
from .ddi import (
    SEVERITIES,
    SEVERITY_CONTRAINDICATED,
    SEVERITY_FORBIDDEN,
    SEVERITY_MILD,
    SEVERITY_MODERATE,
    SEVERITY_SEVERE,
    DdiRule,
    DdiScope,
)
from .drug_label import DrugLabel
from .scope import ScopeElement
from .code_mapping import (
    MAPPING_CONSUMABLE,
    MAPPING_DIAGNOSIS,
    MAPPING_DRUG,
    MAPPING_SERVICE_ITEM,
    CodeMappingLink,
    DiagnosisMapping,
    ServiceItemMapping,
)
from .coding import CODE_SYSTEMS, CodeMapping
from .catalog import (
    MAX_LENGTHS,
    CatalogAlias,
    CatalogVersion,
    CatalogDiff,
    CatalogEntry,
    DrugProtocol,
    PriceStandard,
)

__all__ = [
    "Base",
    "MAPPING_CONSUMABLE",
    "MAPPING_DIAGNOSIS",
    "MAPPING_DRUG",
    "MAPPING_SERVICE_ITEM",
    "CodeMappingLink",
    "DdiRule",
    "DdiScope",
    "DrugLabel",
    "ScopeElement",
    "DiagnosisMapping",
    "ServiceItemMapping",
    "CODE_SYSTEMS",
    "CodeMapping",
    "MAX_LENGTHS",
    "CatalogAlias",
    "CatalogVersion",
    "CatalogDiff",
    "CatalogEntry",
    "DrugProtocol",
    "PriceStandard",
    "SEVERITIES",
    "SEVERITY_CONTRAINDICATED",
    "SEVERITY_FORBIDDEN",
    "SEVERITY_MILD",
    "SEVERITY_MODERATE",
    "SEVERITY_SEVERE",
]
