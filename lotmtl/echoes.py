"""Lines that come back: a prayer said again, a letter quoted, words remembered chapters later.

A reader of the Chinese recognizes them because they are word for word the same, so the English has to
be too. This finds the long sentences that occur in more than one chapter; the translator is then shown
how the earlier chapter put them. Nothing here asks the model anything.
"""
from __future__ import annotations

import re

from .epub_in import Chapter
from .textutil import is_cjk

# Characters a sentence needs to count. Shorter ones that repeat are mostly stock gestures (克莱恩忍不住
# 腹诽了一句), which read better varied; short fixed formulas are the glossary's job.
MIN_CHARS = 14
_SENTENCE = re.compile(r"[^。！？…]+")


def lines(paragraph: str) -> list[tuple[str, str]]:
    """(key, sentence) for each sentence long enough to count. The key ignores punctuation."""
    out = []
    for m in _SENTENCE.finditer(paragraph):
        key = "".join(c for c in m.group() if is_cjk(c))
        if len(key) >= MIN_CHARS:
            out.append((key, m.group().strip(" “”‘’")))
    return out


def repeated_lines(chapters: list[Chapter]) -> dict[str, list[tuple[int, int]]]:
    """Each repeated sentence's key, with the (seq, paragraph) of every chapter it first occurs in.
    Paragraphs count from 1, as in a numbered chapter."""
    seen: dict[str, dict[int, int]] = {}
    for c in chapters:
        for n, p in enumerate(c.paras, 1):
            for key, _ in lines(p):
                seen.setdefault(key, {}).setdefault(c.seq, n)
    return {k: sorted(v.items()) for k, v in seen.items() if len(v) > 1}
