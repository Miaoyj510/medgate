"""剂量单位归一（R5-Q2）。

要点：**别名归一 ≠ 单位换算**。

  · 别名归一（MG / 毫克 / mg → mg）零风险，必须做；
  · 单位换算（g ↔ mg、支 ↔ 盒）有临床口径，必须由药师定规则，
    判定层不做——不可比就判未判定，而不是猜一个系数。

因此本模块只提供"归一"，判定层只接受**归一后逐字相等**的单位。
"""

from __future__ import annotations

import unicodedata

# 归一表：键是各种写法，值是标准单位
UNIT_ALIASES: dict[str, str] = {
    # 质量
    "mg": "mg", "毫克": "mg", "milligram": "mg", "milligrams": "mg",
    "g": "g", "克": "g", "gram": "g", "grams": "g",
    "ug": "ug", "μg": "ug", "微克": "ug", "mcg": "ug",
    "kg": "kg", "千克": "kg", "公斤": "kg",
    # 体积
    "ml": "ml", "毫升": "ml", "milliliter": "ml", "millilitre": "ml",
    "l": "l", "升": "l", "liter": "l", "litre": "l",
    # 生物效价
    "iu": "iu", "国际单位": "iu", "u": "iu",
    # 计数单位（包装单位，不可换算）
    "片": "片", "粒": "粒", "支": "支", "袋": "袋", "丸": "丸",
    "瓶": "瓶", "袋装": "袋", "胶囊": "粒",
}


def _halfwidth(text: str) -> str:
    """全角 → 半角，并去掉空白与常见修饰符。"""
    out = []
    for ch in text:
        if ch.isspace():
            continue
        code = unicodedata.normalize("NFKC", ch)
        out.append(code)
    return "".join(out)


def normalize_unit(raw: str | None) -> str | None:
    """把单位写法归一到标准单位；无法识别时返回 None（不可比）。"""
    if raw is None:
        return None
    text = _halfwidth(str(raw)).lower().replace(".", "")
    if not text:
        return None
    if text in UNIT_ALIASES:
        return UNIT_ALIASES[text]
    # "mg/日" "mg/日2次" 这类带频次后缀的写法：取主单位，后缀另作他用
    for sep in ("/", "每"):
        if sep in text:
            head = text.split(sep, 1)[0].strip()
            if head in UNIT_ALIASES:
                return UNIT_ALIASES[head]
    return None


def units_comparable(a: str | None, b: str | None) -> bool:
    """两个单位是否可比：归一后必须逐字相等（不做换算）。"""
    na, nb = normalize_unit(a), normalize_unit(b)
    return bool(na) and na == nb
