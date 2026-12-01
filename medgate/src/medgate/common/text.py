"""文本归一的公共件（R6-S6）。

此前 `units.py` 用了 NFKC（全角→半角），`elements.py` 的 `norm()` 没用，
结果「２型糖尿病」（全角数字）匹配不上要素 → 落进"未登记要素"未判定。
两侧必须同口径，所以把归一提到这里。
"""

from __future__ import annotations

import unicodedata


def halfwidth(text: str) -> str:
    """全角 → 半角（NFKC），并去掉空白。"""
    out = []
    for ch in text:
        if ch.isspace():
            continue
        out.append(unicodedata.normalize("NFKC", ch))
    return "".join(out)
