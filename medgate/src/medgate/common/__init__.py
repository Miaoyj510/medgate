"""跨模块公共件。

这里放"多处都会用、且必须只有一份"的东西。当前只有时间区间判断
（R5-S7：此前 `_valid_at` 在三个模块各写一份，已经出现行为漂移）。
"""

from .time import overlaps, valid_at

__all__ = ["overlaps", "valid_at"]
