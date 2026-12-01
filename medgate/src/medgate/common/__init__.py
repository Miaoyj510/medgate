"""跨模块公共件。

这里放"多处都会用、且必须只有一份"的东西：
  · `time.py` 时间区间判断（R5-S7：此前 `_valid_at` 有三份实现，已出现行为漂移）
  · `text.py` 文本归一（R6-S6：全角→半角此前只在一处做，元素匹配因此漏配）
"""

from .text import halfwidth
from .time import overlaps, valid_at

__all__ = ["halfwidth", "overlaps", "valid_at"]
