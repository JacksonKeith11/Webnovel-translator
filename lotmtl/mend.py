"""Repairing a source text whose encoding was damaged.

Scraped EPUBs are often converted to GBK or GB2312 on the way, and characters those
encodings lack come out as a half-width "?". In 诡秘之主 that is above all 祂, the
pronoun for a god, which can then appear nowhere in the book. Two kinds of damage:

* A lone "?" is one lost character. It becomes □ (LOST), which can't be mistaken for a
  question mark, and which the prompts explain.
* A garbled run: one byte went missing, so every later two-byte character was read half
  a character out of step ("向了楼下。" became "?枷蛄寺ハ隆?") until the next ASCII
  character, which is usually the "<" of the closing tag. Putting the bytes back in step
  recovers most of the text; characters whose bytes are gone become □.

Everything here is deterministic, and running it twice changes nothing.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from .epub_in import Chapter

LOST = "□"
# Bumped when the repair improves, so a caller can mend an already-stored book again.
MEND_VERSION = "mend-1"

RARE = 40            # a character the book uses less often than this is suspicious
MIN_BOOK = 200_000   # and a book shorter than this is too short to say so

# What is left of the tag a garbled run swallowed: "br />", "p>", "b", 'div class="ad">'.
_TAG_DEBRIS = re.compile(r"^\s*(?:/?(?:br|p|div|span|b)\b[^>\u3000-\u9fff]*>|/?>|(?:br|b|p)\s*/?$)\s*")
_RUN = re.compile(r"\?[^\x00-\x3e\x40-\x7f]*")
_CJK_OR_PUNCT = "\u2010-\u2026\u3000-\u303f\u3400-\u9fff\uff00-\uffef"
_LONE = re.compile(rf"(?<![A-Za-z0-9])\?+(?=[{_CJK_OR_PUNCT}\s?]|$)|(?<=[{_CJK_OR_PUNCT}])\?+")


@dataclass
class Mended:
    lost: int = 0                                      # lone characters marked
    garbled: list[tuple[int, int]] = field(default_factory=list)   # (seq, paragraph) put back in step


def uses_ascii_question_marks(chapters: list[Chapter]) -> bool:
    """Whether "?" is simply how this book writes a question mark."""
    text = [c.title + c.text for c in chapters]
    half, full = sum(t.count("?") for t in text), sum(t.count("？") for t in text)
    return half * 2 > full


def restep(run: str) -> str:
    """Decode a garbled run again, one byte later. "?" stands for two unknown bytes."""
    stream: list[int | None] = []
    for ch in run:
        if ch == "?":
            stream += [None, None]
        else:
            b = ch.encode("gbk", errors="ignore")
            stream += list(b) if len(b) == 2 else [None, None]
    out = []
    pairs = list(zip(stream[1::2], stream[2::2]))
    for n, (hi, lo) in enumerate(pairs, 1):
        if hi == 0xA3 and lo is None:
            out.append("，")      # A3 leads the full-width marks, and nearly all are commas
        elif hi == 0xA1 and lo is None and n == len(pairs):
            out.append("。")      # A1 leads 。…“”, and this one ends the paragraph
        elif hi is None or lo is None:
            out.append(LOST)
        else:
            try:
                out.append(bytes([hi, lo]).decode("gbk"))
            except UnicodeDecodeError:
                out.append(LOST)
    return "".join(out)


def _damage(text: str, common: Counter) -> float:
    """How wrong a stretch looks: characters the rest of the book hardly uses, and holes."""
    return sum(0.5 if c in ("?", LOST) else 1.0 if c > "\x7f" and common[c] < RARE else 0.0
               for c in text)


def restep_paragraph(p: str, common: Counter) -> str | None:
    """The paragraph with its garbled run put back in step, or None if it has none.

    A run starts at a "?" and lasts to the next ASCII character or to a later "?" (which
    may have swallowed one). A paragraph can also hold lone "?"s, so every start and end
    is tried and the least damaged reading wins. It has to be clearly better than leaving
    the text alone, unless the run ends in the remains of a tag, which proves the slip."""
    for m in _RUN.finditer(p):
        run, tail = m.group(), p[m.end():]
        debris = _TAG_DEBRIS.match(tail)
        marks = [i for i, c in enumerate(run) if c == "?" and (i == 0 or run[i - 1] != "?")]
        ends = [len(run)] if debris else \
            [i + 1 for i, c in enumerate(run) if c == "?" and run[i + 1:i + 2] != "?"] + [len(run)]
        best = None
        for start in marks:
            for end in ends:
                if run[start:end].count("?") < 2:
                    continue
                fixed = restep(run[start:end])
                score = _damage(run[:start], common) + _damage(fixed, common) + _damage(run[end:], common)
                if best is None or score < best[0]:
                    best = (score, start, end, fixed)
        enough = common.total() >= MIN_BOOK and _damage(run, common) - (best[0] if best else 0) >= 2
        if best and (debris or enough):
            _, start, end, fixed = best
            rest = tail[debris.end():] if debris else tail
            return p[:m.start() + start] + fixed + run[end:] + rest
    return None


def mend(chapters: list[Chapter]) -> Mended:
    """Repair the chapters in place."""
    done = Mended()
    if uses_ascii_question_marks(chapters):
        return done
    common = Counter(ch for c in chapters for p in c.paras for ch in p)

    def mark(text: str) -> str:
        def sub(m: re.Match) -> str:
            done.lost += len(m.group())
            return LOST * len(m.group())
        return _LONE.sub(sub, text)

    for c in chapters:
        if "?" in c.title:
            c.title = mark(c.title)
        for n, p in enumerate(c.paras, 1):
            if "?" not in p:
                continue
            fixed = restep_paragraph(p, common)
            if fixed is not None:
                done.garbled.append((c.seq, n))
                p = fixed
            c.paras[n - 1] = mark(p)
    return done
