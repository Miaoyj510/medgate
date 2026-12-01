"""编排运行时（增量 1.10）：双闸门并行、冲突检测与汇合。"""

from ..codes import (
    CONFLICT_DATA,
    CONFLICT_SEMANTIC,
    CONFLICT_VERSION,
    STATUS_BLOCKED,
    STATUS_COMPLETED,
    STATUS_DEGRADED,
    STATUS_NEEDS_HUMAN,
)
from .case import CaseResult, run_case
from .intake import IntakeResult, run_intake

__all__ = [
    "CONFLICT_DATA",
    "CONFLICT_SEMANTIC",
    "CONFLICT_VERSION",
    "STATUS_BLOCKED",
    "STATUS_COMPLETED",
    "STATUS_DEGRADED",
    "STATUS_NEEDS_HUMAN",
    "CaseResult",
    "IntakeResult",
    "run_case",
    "run_intake",
]
