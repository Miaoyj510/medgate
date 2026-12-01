"""时间区间判断的单一实现（R5-S7）。

闭区间约定：[start, end]，None 表示该侧无界。
"""

from __future__ import annotations

from datetime import date


def valid_at(day: date, start: date | None, end: date | None) -> bool:
    """区间 [start, end] 是否覆盖 day。"""
    if start is not None and day < start:
        return False
    if end is not None and day > end:
        return False
    return True


def overlaps(
    a_from: date | None, a_to: date | None,
    b_from: date | None, b_to: date | None,
) -> bool:
    """两个闭区间是否重叠（None 视作无穷远）。"""
    if a_to is not None and b_from is not None and a_to < b_from:
        return False
    if b_to is not None and a_from is not None and b_to < a_from:
        return False
    return True
