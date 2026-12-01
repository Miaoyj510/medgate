"""费用侧（闸门一）的判定能力：支付范围（1.6）、限价（1.7）与组合入口。"""

from .gate import CostGateResult, run_cost_gate
from .price import (
    PRICE_COMPLIANT,
    PRICE_MISSING_PRICE,
    PRICE_NOT_PUBLIC,
    PRICE_NO_PRICE_VERSION,
    PRICE_OVER_LIMIT,
    PRICE_SPEC_MISMATCH,
    PRICE_UNIT_MISMATCH,
    PRICE_UNIT_UNKNOWN,
    PriceEvaluation,
    evaluate_price,
)
from .scope import (
    SCOPE_MATCHED,
    SCOPE_NOT_MATCHED,
    SCOPE_NOT_RESTRICTED,
    SCOPE_UNKNOWN,
    ScopeEvaluation,
    evaluate_scope,
)

__all__ = [
    "PRICE_COMPLIANT",
    "PRICE_MISSING_PRICE",
    "PRICE_NOT_PUBLIC",
    "PRICE_NO_PRICE_VERSION",
    "PRICE_OVER_LIMIT",
    "PRICE_SPEC_MISMATCH",
    "PRICE_UNIT_MISMATCH",
    "PRICE_UNIT_UNKNOWN",
    "SCOPE_MATCHED",
    "SCOPE_NOT_MATCHED",
    "SCOPE_NOT_RESTRICTED",
    "SCOPE_UNKNOWN",
    "CostGateResult",
    "PriceEvaluation",
    "ScopeEvaluation",
    "evaluate_price",
    "evaluate_scope",
    "run_cost_gate",
]
