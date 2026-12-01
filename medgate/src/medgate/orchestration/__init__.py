"""编排运行时（增量 1.10）：双闸门并行、冲突检测与汇合。"""

from .case import (
    CONFLICT_DATA,
    CONFLICT_SEMANTIC,
    CONFLICT_VERSION,
    STATUS_BLOCKED,
    STATUS_COMPLETED,
    STATUS_NEEDS_HUMAN,
    CaseResult,
    run_case,
)

__all__ = [
    "CONFLICT_DATA",
    "CONFLICT_SEMANTIC",
    "CONFLICT_VERSION",
    "STATUS_BLOCKED",
    "STATUS_COMPLETED",
    "STATUS_NEEDS_HUMAN",
    "CaseResult",
    "run_case",
]
