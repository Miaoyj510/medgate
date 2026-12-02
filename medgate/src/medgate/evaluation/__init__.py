"""评测与影子运行（增量 1.14）：四层对照评测集、离线评测、对抗测试、影子运行。"""

from .adversarial import (
    cross_domain_probe,
    run_adversarial_suite,
)
from .gold import (
    AnnotationFile,
    apply_external_gold,
    compare_annotations,
    gold_report,
    import_annotations,
)
from .runner import (
    SampleOutcome,
    evaluate_sample,
    run_offline_evaluation,
)
from .shadow import run_shadow, shadow_summary
from .scale import (
    LAYER_TARGETS,
    GeneratedSample,
    audit_samples,
    build_layered_evaluation_set,
)
from .synth import (
    LAYERS,
    EvalSample,
    build_evaluation_set,
    export_dataset,
    load_dataset,
)

__all__ = [
    "LAYERS",
    "LAYER_TARGETS",
    "AnnotationFile",
    "EvalSample",
    "GeneratedSample",
    "SampleOutcome",
    "apply_external_gold",
    "audit_samples",
    "build_evaluation_set",
    "build_layered_evaluation_set",
    "compare_annotations",
    "gold_report",
    "import_annotations",
    "cross_domain_probe",
    "evaluate_sample",
    "export_dataset",
    "load_dataset",
    "run_adversarial_suite",
    "run_offline_evaluation",
    "run_shadow",
    "shadow_summary",
]
