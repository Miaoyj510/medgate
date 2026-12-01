"""用药侧（闸门二）能力：说明书结构化、DDI 图谱与用药安全核查。

增量 1.8：说明书结构化 + 配伍禁忌 / 剂量 / 黑框警告 / 适应症候选
增量 1.9：DDI 相互作用图谱（药品对判定）
"""

from .clinical_importer import (
    import_high_alert_drugs,
    import_hospital_constraints,
    import_indications,
    import_severity_policies,
)
from .ddi import DdiFinding, evaluate_ddi
from .importer import (
    import_ddi_libraries,
    import_ddi_rules,
    import_ddi_scope,
    import_drug_labels,
)
from .review import (
    CHECK_LINES,
    DrugReviewResult,
    LabelLookup,
    evaluate_prescription,
    lookup_label,
    review_prescriptions,
)
from .units import normalize_unit, units_comparable

__all__ = [
    "CHECK_LINES",
    "DdiFinding",
    "DrugReviewResult",
    "LabelLookup",
    "evaluate_ddi",
    "evaluate_prescription",
    "import_ddi_libraries",
    "import_ddi_rules",
    "import_ddi_scope",
    "import_drug_labels",
    "import_high_alert_drugs",
    "import_hospital_constraints",
    "import_indications",
    "import_severity_policies",
    "lookup_label",
    "normalize_unit",
    "review_prescriptions",
    "units_comparable",
]
