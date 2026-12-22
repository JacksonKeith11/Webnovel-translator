"""Small text helpers shared across stages."""
from __future__ import annotations

import hashlib
import json
import re

# CJK Unified Ideographs plus Extension A and the compatibility block. Punctuation
# (full-width commas, quotes) is deliberately not counted: a stray "，" in English
# output is a typo, but a stray ideograph is an untranslated word.
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")

# Separators the source uses between the parts of a transliterated Western name:
# 克莱恩.莫雷蒂, 克莱恩·莫雷蒂, 克莱恩・莫雷蒂 all mean "Klein Moretti".
NAME_DOTS = ".·・•‧"


def cjk_chars(text: str) -> list[str]:
    return _CJK.findall(text)


def is_cjk(ch: str) -> bool:
    return "\u3400" <= ch <= "\u9fff"


def has_cjk(text: str) -> bool:
    return bool(_CJK.search(text))


def sha(*parts: object) -> str:
    """Stable content hash of any JSON-serialisable parts."""
    h = hashlib.sha256()
    for p in parts:
        if not isinstance(p, str):
            p = json.dumps(p, ensure_ascii=False, sort_keys=True)
        h.update(p.encode("utf-8"))
        h.update(b"\x1f")
    return h.hexdigest()[:24]


def normalize_space(text: str) -> str:
    """Collapse whitespace, including the ideographic space U+3000."""
    return re.sub(r"[\s\u3000]+", " ", text).strip()


_CN_DIGITS = {"零": 0, "〇": 0, "○": 0, "一": 1, "二": 2, "两": 2, "兩": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000, "萬": 10000}


def cn_to_int(s: str) -> int | None:
    """Parse a chapter number written in Arabic, full-width or Chinese numerals."""
    s = s.strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    if len(s) > 1 and all(ch in _CN_DIGITS or ch.isdigit() for ch in s):   # 一〇五, digit by digit
        s = "".join(str(_CN_DIGITS.get(ch, ch)) for ch in s)
    if s.isdigit():
        return int(s)
    total, section, digit = 0, 0, 0
    for ch in s:
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            if unit == 10000:
                total += (section + digit) * unit
                section = 0
            else:
                section += (digit or 1) * unit
            digit = 0
        else:
            return None
    return total + section + digit
